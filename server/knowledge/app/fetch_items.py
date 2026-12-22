"""`knowledge.get` of several documents (`items`): each item read as a read of one document
is, in the order the call named them, and fitted together to the reply budget.

Each item's namespace is authorized alone (`authorize_items`): the transport checked the
call's `namespace` only. An item in a namespace the caller cannot read is answered as a
missing document is, before any read of it, so neither its row nor the document that
replaces it is looked up. Each other namespace the caller reads leaves what a call that
names it leaves, before any item is read: the audit row of a restricted one, and the
judgement of its history rules, whose denial refuses the call; so does an item that names
a catalogue card the reader is shown beside a field a card refuses
(`catalog_fetch.check_shown`). Under a reply budget the items are served in order while
they fit beside what the rest take as deferred items; the first is served, a page of it
when it is long (its own `cut.next` reads on), or the call is refused, and the rest
answer `deferred: true`, read by the answer's `cut.next`. A deferred item read in a batch
keeps nothing of its read: its publication proofs are dropped with it.
The handler of one read is passed in (`read_one`), so this module imports nothing of
it."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Sequence
from typing import Any, Final

from server.code.domain import units
from server.core import request_tail
from server.core.errors import ReplyBudgetTooSmallError
from server.core.read_envelope import Cut, NextCall, ReplyBudget, budget_share, current_budget
from server.identity.app import policy_gate
from server.identity.app.restricted_access import named_namespaces
from server.knowledge.api.models_knowledge import (
    DocumentAnswer,
    FetchItem,
    FetchItemOut,
    KnowledgeGetInput,
    KnowledgeGetOutput,
)
from server.knowledge.domain.fetch_page import PAGE_MARGIN_CHARS
from server.memory.domain import prompt_fence
from server.observability.budget_shape import note_budget_shape
from server.operations.reply_shape import REPLY_CHARS_WIRE_MAX

OP: Final = "knowledge.get"
# not a setting: the reads one call runs side by side; the ClickHouse pool bounds the total
_ITEM_READS_AT_ONCE: Final = 8
# The budget shape of a call of several documents (`OP_SHAPE_BUDGETS_P99_MS`).
ITEMS_SHAPE: Final = "items"
# The input fields a refusal of a call of several documents offers to narrow by: the top
# level's `chars` and `lines` are refused beside `items`, so the text names each item's.
_ITEMS_NARROW: Final = ("items", "fields")
_ITEMS_HINTS: Final = {"items": "items (fewer, or each with its own chars or lines)"}
# What an item's read gets back of the room the budget leaves beside the rest: the margin
# its page keeps for what the sent reply adds, which `_held` holds once for the answer,
# less what a served item adds to the answer its page was fitted in (`"deferred": false`).
_SHARE_GIVEN_BACK: Final = (
    PAGE_MARGIN_CHARS
    - units.reply_chars({"found": True, "deferred": False})
    + units.reply_chars({"found": True})
)

ReadOne = Callable[[KnowledgeGetInput], Awaitable[KnowledgeGetOutput]]


def item_input(input: KnowledgeGetInput, item: FetchItem) -> KnowledgeGetInput:
    """The read of one document `item` names: the call with the item's address, namespace
    and range in place of its list."""
    return input.model_copy(
        update={
            "items": None,
            "source_uri": item.source_uri,
            "namespace": _namespace(input, item),
            "lines": item.lines,
            "chars": item.chars,
        }
    )


async def authorize_items(org: str, namespaces: Iterable[str]) -> frozenset[str]:
    """The namespaces among `namespaces` the caller reads, each checked alone as a
    namespace a reference names is (`restricted_access.named_namespaces`): a mirror's
    name, one past its bound and one whose check failed or could not be verified are left
    out, the last two marking the request unverified, and a restricted one that passes
    leaves its audit row. Then the history rules of each judge the call, one after the
    other (`policy_gate.gate_namespace`): an enforcing denial raises
    `PolicyForbiddenError`, refusing the call as it refuses a call that names that
    namespace."""
    readable = await named_namespaces(org, namespaces, op=OP, transport="op")
    for name in sorted(readable):
        await policy_gate.gate_namespace(OP, org, name)
    return readable


async def handle_items(
    input: KnowledgeGetInput, read_one: ReadOne, keep: frozenset[str] | None
) -> KnowledgeGetOutput:
    """The answer of a call that names `items` (checked and counted by the caller): each
    item served, read by `read_one` and projected to `keep`, then each deferred, with the
    `cut.next` that reads the deferred ones. Raises `ReplyBudgetTooSmallError` when the
    budget serves neither the first item nor a page of it beside the rest held as
    deferred."""
    from server.knowledge.app import catalog_fetch  # the catalogue imports this module

    # In the request's own context: a shape an item's read notes in its gathered task is
    # lost to the transport.
    note_budget_shape(ITEMS_SHAPE)
    items = input.items or []
    readable = await authorize_items(
        input.org, {_namespace(input, item) for item in items} - {input.namespace}
    ) | {input.namespace}
    # Before any item is read, so a refusal does not depend on where the budget defers.
    for item in items:
        if _namespace(input, item) in readable:
            await catalog_fetch.check_shown(item_input(input, item))

    async def one(item: FetchItem) -> tuple[FetchItemOut, Callable[[], None]]:
        """The item's answer, and what keeps the publication proofs its read retained,
        called once the item is served."""
        with request_tail.publication_group() as publication:
            namespace = _namespace(input, item)
            if namespace not in readable:
                return _missing(item.source_uri, namespace, keep), publication.commit
            answer = await read_one(item_input(input, item))
            return _as_item(answer, namespace), publication.commit

    budget = current_budget()
    held, room = 0, None
    if budget.chars is not None:
        held = _held(input, items, budget)
        room = budget.chars - held
    served: list[FetchItemOut] = []
    used = 0
    # Each item is read under what the budget leaves beside the rest held as deferred, with
    # its page's margin given back, so a page of a long first item fits.
    with budget_share(None if room is None else room + _SHARE_GIVEN_BACK):
        for start in range(0, len(items), _ITEM_READS_AT_ONCE):
            chunk = items[start : start + _ITEM_READS_AT_ONCE]
            for read in await asyncio.gather(*map(one, chunk), return_exceptions=True):
                if isinstance(read, ReplyBudgetTooSmallError) and served:
                    break  # a later item no page of which fits waits for its own call
                if isinstance(read, BaseException):
                    raise _widened(read, held, budget)
                answer, keep_proofs = read
                if room is not None:  # measured under a budget alone
                    size = _sent_size(answer, fenced=budget.fences_copied_text)
                    if used + size > room:
                        if served:
                            break
                        # A first item with no text to page (a missing one, `fields`
                        # without `content`) is served whole or not at all.
                        raise _too_small(held + size, budget)
                    used += size
                keep_proofs()
                served.append(answer)
            if len(served) < start + len(chunk):
                break  # an item did not fit: it and the rest are deferred
    return _answer(input, served, items[len(served) :], budget)


def _sent_size(answer: FetchItemOut, *, fenced: bool) -> int:
    """What `answer` takes in the reply, as `units.reply_chars` measures it. When the
    transport sends it `fenced` (`ReplyBudget.fences_copied_text`, MCP), a document copied
    from outside Loom is measured fenced, with the line that says what the markers mean,
    as its page was fitted (`document_reads._without_text`)."""
    sent = answer.model_dump(mode="json")
    if not fenced:
        return units.reply_chars(sent)
    sent, count = prompt_fence.fence_untrusted(sent, prompt_fence.new_nonce())
    return units.reply_chars(sent) + (len(prompt_fence.UNTRUSTED_NOTE) + 1 if count else 0)


def _missing(source_uri: str, namespace: str, keep: frozenset[str] | None) -> FetchItemOut:
    """The item of an address that holds no document the caller may read: a missing one
    and one in a namespace the caller cannot read answer alike."""
    out = FetchItemOut(found=False, source_uri=source_uri, namespace=namespace)
    out._projection = keep
    return out


def _as_item(answer: KnowledgeGetOutput, namespace: str) -> FetchItemOut:
    """`answer`, a read of one document, as an item read in `namespace`, with what it keeps
    unserved: its projection and what its read receipt names."""
    values = {name: getattr(answer, name) for name in DocumentAnswer.model_fields}
    item = FetchItemOut.model_construct(
        answer.model_fields_set | {"namespace"}, **{**values, "namespace": namespace}
    )
    item.__pydantic_private__ = dict(answer.__pydantic_private__ or {})
    return item


def _namespace(input: KnowledgeGetInput, item: FetchItem) -> str:
    return item.namespace or input.namespace


def _answer(
    input: KnowledgeGetInput,
    served: list[FetchItemOut],
    rest: Sequence[FetchItem],
    budget: ReplyBudget,
) -> KnowledgeGetOutput:
    """The answer of `served` then `rest` deferred, with the cut whose `next` reads `rest`."""
    deferred = [
        FetchItemOut(source_uri=item.source_uri, namespace=_namespace(input, item), deferred=True)
        for item in rest
    ]
    cut = None
    if rest:
        cut = Cut(reason=budget.cut_reason, remaining=len(rest), next=_next_call(input, rest))
    return KnowledgeGetOutput(
        found=any(item.found for item in served),
        source_uri="",
        items=[*served, *deferred],
        truncated=bool(rest),
        cut=cut,
    )


def carried_arguments(input: KnowledgeGetInput) -> dict[str, Any]:
    """The arguments every continuation of `input` sends again, each only when set: those
    that select which text of a document is read, `fields` and the call's own
    `reply_chars`."""
    arguments: dict[str, Any] = {}
    if input.include_superseded:
        arguments["include_superseded"] = True
    if input.include_hidden:
        arguments["include_hidden"] = True
    if input.machine_authored != "demote":
        arguments["machine_authored"] = input.machine_authored
    if input.reply_chars is not None:
        arguments["reply_chars"] = input.reply_chars
    if input.fields:
        arguments["fields"] = list(input.fields)
    return arguments


def _next_call(input: KnowledgeGetInput, rest: Sequence[FetchItem]) -> NextCall:
    """The call that reads `rest`: the same call with them as its items."""
    items = [item.model_dump(exclude_none=True) for item in rest]
    return NextCall(
        op=OP,
        arguments={"namespace": input.namespace, "items": items, **carried_arguments(input)},
    )


def _held(input: KnowledgeGetInput, items: Sequence[FetchItem], budget: ReplyBudget) -> int:
    """What the answer takes beside the items it serves, at most: every item deferred, the
    cut that reads them all, its `reply_chars`, when the call sends one, at the widest a
    call may send, and room for what the sent reply adds, as the reply is measured. So the
    least budget a refusal names serves the call when it is sent back as `reply_chars`,
    whatever its digits."""
    if input.reply_chars is not None:
        input = input.model_copy(update={"reply_chars": REPLY_CHARS_WIRE_MAX})
    skeleton = _answer(input, [], items, budget)
    return units.reply_chars(skeleton.model_dump(mode="json")) + PAGE_MARGIN_CHARS


def _widened(error: BaseException, held: int, budget: ReplyBudget) -> BaseException:
    """`error`, raised reading the first item; a budget refusal, which names the least
    share the item's read pages it under, names the least budget that leaves that share
    beside the rest (`held`)."""
    if not isinstance(error, ReplyBudgetTooSmallError):
        return error
    return _too_small(int(error.extra["min_reply_chars"]) - _SHARE_GIVEN_BACK + held, budget)


def _too_small(min_reply_chars: int, budget: ReplyBudget) -> ReplyBudgetTooSmallError:
    """The refusal of a budget that serves no page of the first item beside the rest:
    it names the least that does and offers to send fewer items."""
    assert budget.chars is not None and budget.bound_by is not None  # a refusal had a budget
    return ReplyBudgetTooSmallError(
        min_reply_chars=min_reply_chars,
        bound_by=budget.bound_by,
        chars=budget.chars,
        narrow=_ITEMS_NARROW,
        hints=_ITEMS_HINTS,
    )
