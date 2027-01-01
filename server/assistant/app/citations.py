"""Check operation and setting names against this build's public documentation and the
answer's own reads."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from typing import Any, Final

from server.assistant.app import evidence
from server.assistant.app.tools import Receipt
from server.assistant.domain import names
from server.help.app import docs as help_docs
from server.help.domain import index as help_index

# The fields of a result that echo its call rather than what it read, so the copy they hold
# of a name the model wrote into its call never makes the name known. At any depth, since
# each section of a `search.query` result carries them as a whole result does: the options
# served otherwise than asked and the call that reads the rest. At the top of an
# `insights.query` result: the columns (an unnamed one is named by its expression), the
# statement it ran and its report of the document sets it was sent. At the top of a
# `knowledge.query` result: the columns its plan named and the receipt, which holds the
# plan, its parameters and the statement it compiled to.
_ECHOES: Final = frozenset({"applied", "cut"})
_ECHOES_BY_OP: Final[Mapping[str, frozenset[str]]] = {
    "insights.query": _ECHOES | {"columns", "statement", "doc_sets"},
    "knowledge.query": _ECHOES | {"columns", "receipt"},
}


async def unknown_names(answer_text: str, receipts: Sequence[Receipt]) -> list[str]:
    """The op and LOOM_* names `answer_text` writes that this build neither serves nor
    documents and that no result of `receipts`, the answer's reads that answered, holds
    verbatim (`names.quoted`) where it found something, outside the fields that echo its
    call (`_returned_strings`); none when the documentation cannot be read, since every
    name it writes would then look unknown. A refused call, a repeat and the caller's
    history are no receipt, so none of them makes a name known."""
    ix = await help_docs.index()
    if ix is None:
        return []
    unknown = names.unknown(answer_text, _known(ix))
    if not unknown:
        return unknown
    held = names.quoted(unknown, (text for r in receipts for text in _returned_strings(r)))
    return [name for name in unknown if name not in held]


def _returned_strings(receipt: Receipt) -> Iterator[str]:
    """Every string `receipt`'s result holds, at any depth, outside the fields that echo
    its call: its op's at the top (`_ECHOES_BY_OP`), `_ECHOES` below it. A read that found
    nothing, as the support rule reads it (`evidence.call_row`), and an item of a read of
    several left unread (`_missed`) read nothing, so none of their strings counts: a code
    search that abstains names the identifier it was sent in its reason. A field of the
    read's own data with one of those names is skipped too, which can leave a name
    unknown but never makes one known."""
    if not evidence.call_row(receipt).found:
        return
    echoes = _ECHOES_BY_OP.get(receipt.op, _ECHOES)
    stack: list[Any] = [value for key, value in receipt.result.items() if key not in echoes]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            yield item
        elif isinstance(item, dict):
            if not _missed(item):
                stack.extend(value for key, value in item.items() if key not in _ECHOES)
        elif isinstance(item, list):
            stack.extend(item)


def _missed(item: Mapping[str, Any]) -> bool:
    """Whether `item`, of a read of several, found nothing: its `found` is false, or null
    when it was left unread. Such an item still echoes the `source_uri` the call sent."""
    return item.get("found", True) is not True


# What `_known` built, and for which index: the index lives as long as the process.
_known_for: tuple[help_index.Index, names.Known] | None = None


def _known(ix: help_index.Index) -> names.Known:
    """What this build knows: its ops, its environment variables and its documentation's
    identifiers, built once per index."""
    global _known_for
    if _known_for is not None and _known_for[0] is ix:
        return _known_for[1]
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.settings import Settings
    from server.settings._env import NON_SETTINGS_ENV, NON_SETTINGS_ENV_PREFIXES

    known = names.Known(
        ops=frozenset(OPERATIONS_BY_NAME),
        groups=frozenset(n.split(".", 1)[0] for n in OPERATIONS_BY_NAME),
        env=frozenset(f"LOOM_{f.upper()}" for f in Settings.model_fields) | NON_SETTINGS_ENV,
        env_prefixes=tuple(NON_SETTINGS_ENV_PREFIXES),
        documented=ix.identifiers,
    )
    _known_for = (ix, known)
    return known


__all__ = ["unknown_names"]
