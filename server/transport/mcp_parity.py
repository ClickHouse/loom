"""MCP transport — the input fields each listing leaves out of a tool's schema, as data.

A listing's tool schema holds the op's input fields minus a hidden list. Every name on the
list comes from a declaration: the identity the server fills, a field's `MCP_HIDDEN` mark,
the dashboard-only fields, the assistant toolset's argument tables, the `context` fixed
sets, and the lists below for the tiers that list fewer options and for the hand-written
`loom_search` schema. `tests/unit/test_mcp_stable_parity.py` holds every listing that
carries an op with a contract to its fields minus `hidden_fields`, so a field added to the
op and missing from both the schema and these lists fails there, by toolset and name. A
hidden field is still served when a call sends it. Pure, no I/O.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Literal

from pydantic.fields import FieldInfo

from server.operations.base import MCP_HIDDEN, Operation
from server.operations.toolsets import (
    _MCP_CONTEXT_OPS,
    ASSISTANT_DROPPED_ARGS,
    ASSISTANT_FORCED_ARGS,
    CONTEXT_TOOLSET,
    MCP_TOOLSETS,
    SYNTHETIC_TOOL_OPS,
    is_assistant,
    namespace_from_connection,
    toolset_parts,
)
from server.transport.mcp_config import _LOOM_SEARCH_TOOL_NAME
from server.transport.mcp_context import CONTEXT_FIXED_SETS
from server.transport.mcp_schemas import _HIDDEN_IDENTITY_PROPS, _HIDDEN_OP_PROPS

# Why a listing leaves a field out: the server fills it (`identity`), the field is marked
# `MCP_HIDDEN`, the dashboard alone sends it (`blob`), the assistant toolset forces or
# drops it, the tier lists fewer options (`tier`), or a `context` listing lists its fixed
# set (`context_set`).
HiddenReason = Literal[
    "identity",
    "mcp_hidden",
    "blob",
    "assistant_forced",
    "assistant_dropped",
    "tier",
    "context_set",
]

# The fields the hand-written `loom_search` schema leaves out on every listing: those the
# model's search sets alone (`namespace`, which the server selects, the ranking and
# pipeline knobs), and options the listing has no room for.
_SEARCH_UNLISTED = frozenset(
    {
        "block_types",
        "body_budget_tokens",
        "brute_force",
        "collapse_documents",
        "collapse_sections",
        "contains_whole",
        "date",
        "dedupe",
        "exclude",
        "facet_values",
        "formats",
        "include_per_item",
        "include_turns",
        "kinds",
        "kinds_first",
        "lexical_weight",
        "lifecycle",
        "linked_to",
        "literal",
        "match",
        "min_similarity",
        "namespace",
        "namespace_scope",
        "namespaces",
        "narrow_spans",
        "not_linked",
        "order",
        "prefer",
        "recheck_permissions",
        "reply_chars",
        "rerank",
        "rewrite",
        "search_mode",
        "session_ids",
        "source_classes",
        "sources",
        "uri_prefix",
    }
)
# The coding and tasks tiers sit at their listing's ceiling, so `loom_search` there also
# leaves out its tag, section, shaping, facet and linked-item options and its live
# deadline, and the coding tier its date window.
_SEARCH_UNLISTED_BY_BOTH_TIERS = _SEARCH_UNLISTED | {
    "coverage",
    "exclude_tags",
    "expand",
    "facet_counts",
    "facets",
    "fields",
    "format",
    "live_deadline_ms",
    "sections",
    "snippet_chars",
    "tags_every",
}

# Per hand-written tool, per toolset part, the input fields its schema leaves out. A part
# with no entry lists the tool as `BASE_FALLBACK` does, and a union leaves out what any of
# its parts does. The names are written here, never read from the schema.
SYNTHETIC_HIDDEN: Mapping[str, Mapping[str, frozenset[str]]] = {
    _LOOM_SEARCH_TOOL_NAME: {
        "core": _SEARCH_UNLISTED,
        "coding": _SEARCH_UNLISTED_BY_BOTH_TIERS | {"since", "until"},
        "tasks": _SEARCH_UNLISTED_BY_BOTH_TIERS,
    },
}
# atomic, tracker, readonly and all list `loom_search` as core does.
BASE_FALLBACK = "core"

# The listings the parity covers and the reference tables: every toolset, and the unions
# of `context` with core and with coding.
PARITY_TOOLSETS: tuple[str, ...] = (*MCP_TOOLSETS, "core+context", "coding+context")

# Per toolset part, per registry op, the fields its listing leaves out. On coding, a bot's
# write that declares nothing after reading nothing is stored unchecked, and the one
# refusal that names `labels` answers a call that sent it.
TIER_HIDDEN: Mapping[str, Mapping[str, frozenset[str]]] = {
    "coding": {
        "memory.set": frozenset({"labels"}),
        "working_memory.set": frozenset({"labels"}),
    },
}


def _union(lists: Iterable[frozenset[str]]) -> frozenset[str]:
    return frozenset().union(*lists)


def synthetic_hidden(tool: str, toolset: str) -> frozenset[str]:
    """The input fields hand-written tool `tool` leaves out on `toolset`."""
    by_part = SYNTHETIC_HIDDEN.get(tool)
    if not by_part:
        return frozenset()
    parts = toolset_parts(toolset) or (BASE_FALLBACK,)
    return _union(by_part.get(part, by_part[BASE_FALLBACK]) for part in parts)


def tier_hidden(op_name: str, toolset: str) -> frozenset[str]:
    """The input fields registry op `op_name` leaves out on `toolset`."""
    return _union(
        TIER_HIDDEN.get(part, {}).get(op_name, frozenset()) for part in toolset_parts(toolset)
    )


def listed_tool(op: Operation, toolset: str) -> str | None:
    """The tool name that carries `op` on `toolset`'s default listing, or None."""
    # mcp_tools reads this module's lists, so it is imported only when a listing is asked for.
    from server.transport.mcp_tools import listed_tool_names

    return op.mcp_tool_name if op.mcp_tool_name in listed_tool_names(toolset) else None


def _marked(info: FieldInfo) -> bool:
    """Whether an input field carries the `MCP_HIDDEN` mark."""
    extra = info.json_schema_extra
    return isinstance(extra, dict) and MCP_HIDDEN.items() <= extra.items()


def hidden_fields(op: Operation, toolset: str) -> dict[str, HiddenReason]:
    """The op's input fields the tool on `toolset` does not list, each with its reason,
    computed from declarations: the identity rule, field marks, the dashboard-only fields,
    the assistant argument tables, and the declared synthetic, tier and context lists."""
    wire = {name: info.alias or name for name, info in op.input_model.model_fields.items()}
    fields = set(wire.values())
    out: dict[str, HiddenReason] = {}

    def hide(names: Iterable[str], reason: HiddenReason) -> None:
        for name in sorted(fields.intersection(names)):
            out.setdefault(name, reason)

    hide(_HIDDEN_IDENTITY_PROPS, "identity")
    parts = toolset_parts(toolset)
    context = CONTEXT_TOOLSET in parts
    tool = op.mcp_tool_name
    if op.name in SYNTHETIC_TOOL_OPS and not is_assistant(toolset):
        # The hand-written schema; on a `context` union, the fixed set plus the other
        # parts' schema.
        parent = "+".join(part for part in parts if part != CONTEXT_TOOLSET)
        unlisted = synthetic_hidden(tool, parent) if parent else fields
        if context:
            hide(unlisted - set(CONTEXT_FIXED_SETS[tool]), "context_set")
        else:
            hide(unlisted, "tier")
        return out
    if context and op.name in _MCP_CONTEXT_OPS:
        hide(fields - set(CONTEXT_FIXED_SETS[tool]), "context_set")
    else:
        hide(
            (wire[name] for name, info in op.input_model.model_fields.items() if _marked(info)),
            "mcp_hidden",
        )
        hide(_HIDDEN_OP_PROPS.get(op.name, ()), "blob")
    hide(tier_hidden(op.name, toolset), "tier")
    if is_assistant(toolset):
        hide(ASSISTANT_FORCED_ARGS.get(op.name, {}), "assistant_forced")
        dropped = {"namespace"} if namespace_from_connection(op.name) else set()
        hide(ASSISTANT_DROPPED_ARGS | dropped, "assistant_dropped")
    return out
