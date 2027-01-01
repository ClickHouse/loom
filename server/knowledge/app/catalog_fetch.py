"""`knowledge.get` of a catalogue card's address, `catalog://<namespace>/<card>` or, for a
provider's card, `catalog://<namespace>/<type>/<card>`, the call a catalogue hit's `next`
makes (docs/features/knowledge.md, Catalogue hits): the card as its reader is shown it,
rendered as Markdown. The address reads the namespace the request names and the card now.
An address that names no card the reader is shown (one that does not exist, one the
reader may not see, one of another namespace or in another spelling) is read as a
document's, so a document an earlier build stored at a `catalog://` address stays readable
(`card_of`, `get`). A read of a card from its start, by a request whose receipts tell it
from another caller's, leaves a `catalog_card` read receipt under the card's type and
name, which the catalogue section's usage prior counts (`note_card`): a later page of the
read, or a span that starts further in, leaves none."""

from __future__ import annotations

import json
from collections.abc import Iterable
from typing import Any

from server.auth import reach
from server.core.errors import ValidationError
from server.knowledge.api.models_catalog import (
    CatalogCard,
    CatalogItem,
    ClocksView,
    CompositeCardView,
    ExampleResult,
    LiveCardView,
    LiveOperationView,
    LiveParamView,
    ModeView,
)
from server.knowledge.api.models_knowledge import KnowledgeGetInput, KnowledgeGetOutput
from server.knowledge.app import catalog
from server.knowledge.app.catalog_probe import RANK_DEPTH
from server.knowledge.domain import doc_lines
from server.knowledge.domain.catalog_card import (
    CardAddress,
    CardExample,
    parse_card_uri,
    rung_text,
)
from server.knowledge.domain.hidden_text import Served
from server.live.domain.model import MODE_WORDS
from server.memory.app.read_receipts import card_item, note_card

CARD_FIELDS_REFUSED = (
    "catalog:// addresses a current catalogue card: include_superseded, known_as_of, "
    "revision, draft, draft_id, include_turns, turns_cursor and include_hidden do not apply. "
    "Send the address without them."
)


def check(input: KnowledgeGetInput) -> None:
    """Refuse the fields of a read of a document's past, drafts, turns or hidden text."""
    if _refused(input):
        raise ValidationError(CARD_FIELDS_REFUSED)


async def check_shown(input: KnowledgeGetInput) -> None:
    """`check` before the read, for an item of a read of several and for an example's
    call at a card write (`catalog_probe.check_shown`): the fields are refused when the
    address names a card the reader is shown, which is looked up (`catalog.card_shown`)
    only when one of them is sent. Any other address is a document's, which takes them."""
    address = card_of(input)
    if address is None or not _refused(input):
        return
    if await catalog.card_shown(input.org, input.namespace, address.card, address.card_type):
        raise ValidationError(CARD_FIELDS_REFUSED)


def _refused(input: KnowledgeGetInput) -> bool:
    return bool(
        input.include_superseded
        or input.known_as_of is not None
        or input.revision is not None
        or input.draft is not None
        or input.draft_id is not None
        or input.include_turns
        or input.turns_cursor is not None
        or input.include_hidden
    )


def card_of(input: KnowledgeGetInput) -> CardAddress | None:
    """The card `input.source_uri` spells in `input.namespace`, the namespace the
    transport authorized; None for any other address, which `knowledge.get` reads as a
    document."""
    parsed = parse_card_uri(input.source_uri)
    return parsed if parsed is not None and parsed.namespace == input.namespace else None


async def get(input: KnowledgeGetInput, address: CardAddress) -> KnowledgeGetOutput | None:
    """The card `address` names in `input.namespace` (`card_of`) with its whole text to
    serve (`_served`), noted under its type and name for the answer's read receipt when
    the read starts at the card's start (`_from_start`); None when the reader is shown no
    card of that type and name, and `knowledge.get` reads the address as a document."""
    card = await catalog.full_card(input.org, input.namespace, address.card, address.card_type)
    if card is None:
        return None
    if _from_start(input):
        note_card(card.namespace, card.type, card.name)
    content = render_card(card)
    output = KnowledgeGetOutput(
        found=True,
        source_uri=input.source_uri,
        namespace=input.namespace,
        title=f"{card.name} ({card.kind})",
        description=card.description or "",
        content=content,
        format="markdown",
        tags=list(card.tags),
        metadata={"card_type": card.type, "namespace": card.namespace},
        body_total=len(content),
        line_count=doc_lines.line_count(content),
    )
    output._served = Served(text=content, omitted=0, passages=(), stale=False)
    output._card = card_item(card.namespace, card.type, card.name)
    return output


def _from_start(input: KnowledgeGetInput) -> bool:
    """Whether the read starts at the card's first character: no later page of a read
    (`reply_offset`) and no `chars` or `lines` span that starts further in, so each read
    of a card counts once."""
    return (
        not input.reply_offset
        and (input.chars is None or input.chars.start == 0)
        and (input.lines is None or input.lines.start == 1)
    )


def _mode_lines(mode: ModeView) -> list[str]:
    ceilings = [
        f"capability {rung_text(mode.capability_ceiling)}",
        f"terms {rung_text(mode.terms_ceiling)}",
    ]
    if mode.admin_choice is not None:
        ceilings.append(f"admin choice {rung_text(mode.admin_choice)}")
    lines = [f"- Mode: {rung_text(mode.computed)} (ceilings: {', '.join(ceilings)})"]
    if mode.missing:
        lines.append(f"- Missing for a higher mode: {', '.join(mode.missing)}")
    return lines


def _clock_lines(clocks: ClocksView) -> list[str]:
    lines: list[str] = []
    for name in ("content", "permissions", "discoverability", "deletion"):
        clock = getattr(clocks, name)
        if clock is not None:
            at = clock.at.isoformat() if clock.at is not None else "never"
            lines.append(f"- {name}: {clock.state}, last at {at}, bound {clock.bound_s}s")
    return lines


def _item_line(item: CatalogItem) -> str:
    parts = [p for p in (item.listing_state, item.content_state) if p]
    if item.documents is not None:
        parts.append(f"{item.documents} documents")
    said = f": {item.description}" if item.description else ""
    states = f" ({', '.join(parts)})" if parts else ""
    return f"- {item.name} (`{item.key}`){states}{said}"


def _example_lines(example: CardExample) -> list[str]:
    """An example's question, then the read that answers it and what the answer shows."""
    lines = [f"- {example.query}"]
    if (call := example.expected_call) is not None:
        arguments = json.dumps(call.arguments, separators=(",", ":"), ensure_ascii=False)
        lines.append(f"  - Call: `{call.op}` with {arguments}")
    if (prop := example.expected_property) is not None:
        hits = "1 hit" if prop.min_hits == 1 else f"{prop.min_hits} hits"
        expects = f"at least {hits}" + (" from this source" if prop.from_source else "")
        lines.append(
            f"  - Expects: {expects}" + (f' holding "{prop.contains}"' if prop.contains else "")
        )
    return lines


def _result_line(result: ExampleResult) -> str:
    """An example's outcome, its reason and where the catalogue ranked the card for it."""
    line = f"- Example {result.example + 1}: {result.outcome}"
    if result.reason:
        line += f" ({result.reason})"
    if result.card_rank:
        line += f", card ranked {result.card_rank}"
    elif result.card_rank == 0:
        line += f", card not in the first {RANK_DEPTH} catalogue hits"
    return line


def _section(title: str, lines: Iterable[str]) -> list[str]:
    body = list(lines)
    return ["", f"## {title}", *body] if body else []


def _cell(text: str) -> str:
    """`text` as one Markdown table cell: on one line, `|` escaped."""
    return " ".join(text.split()).replace("|", "\\|")


def _param(p: LiveParamView) -> str:
    said = f": {p.description}" if p.description else ""
    return f"`{p.name}` {p.type}{'' if p.required else ', optional'}{said}"


def _probe(op: LiveOperationView) -> str:
    at = f" at {op.probed_at.isoformat()}" if op.probed_at is not None else ""
    why = f" ({op.probe_reason})" if op.probe_reason else ""
    return f"{op.probe_state}{at}{why}"


def _live_lines(live: LiveCardView) -> list[str]:
    """A live source's operations as a table, with whose credential each reads, an example
    call of each, its schema cards and whether it runs ad hoc SQL."""
    rows = [
        "| operation | title | reads as | parameters | probe |",
        "| --- | --- | --- | --- | --- |",
        *(
            f"| `{op.address}` | {_cell(op.title)} | {MODE_WORDS[op.credential_mode]} | "
            f"{_cell('; '.join(map(_param, op.params))) or 'none'} | {_cell(_probe(op))} |"
            for op in live.operations
        ),
    ]
    examples = [
        f"- `{op.example.op}` `{json.dumps(op.example.arguments, sort_keys=True)}`"
        for op in live.operations
    ]
    out = _section("Operations", rows if live.operations else ())
    out += _section("Example calls", examples)
    out += _section("Schema cards", (f"- `{address}`" for address in live.schema_cards))
    out += _section("Ad hoc SQL", [f"- {'on' if live.ad_hoc_sql else 'off'}"])
    return out


def _composite_lines(composite: CompositeCardView) -> list[str]:
    """A composite read's parameters as a table, its parts, and the `live.query` call
    that runs it, for the audience the request named (`reach.sent_argument`): Loom's own
    text, around the parameters' admin-written descriptions."""
    props: dict[str, Any] = composite.params.get("properties") or {}
    required = set(composite.params.get("required") or ())
    rows = [
        "| parameter | type | required | default | description |",
        "| --- | --- | --- | --- | --- |",
        *(
            f"| `{name}` | {_param_type(p)} | {'yes' if name in required else 'no'} | "
            f"{_cell(json.dumps(p['default'])) if 'default' in p else ''} | "
            f"{_cell(str(p.get('description') or ''))} |"
            for name, p in props.items()
        ),
    ]
    call = {"calls": [{"id": "1", **composite.example}], **reach.sent_argument()}
    out = _section("Parameters", rows if props else ())
    out += _section(
        "Parts", (f"- `{p.get('id', '')}`: {p.get('kind', '')}" for p in composite.parts)
    )
    out += _section(
        "Call", [f"- `live.query` with `{json.dumps(call, sort_keys=True, ensure_ascii=False)}`"]
    )
    return out


def _param_type(prop: dict[str, Any]) -> str:
    kind = str(prop.get("type") or "")
    return "strings" if kind == "array" else kind


def render_card(card: CatalogCard) -> str:
    """The card as Markdown: its name, description and facts, then its clocks, facets,
    items, data sets, examples with the read each expects, and last probe, each part it
    holds, a live source's operations, schema cards and ad hoc SQL switch, and a composite
    read's parameters, parts and call."""
    out = [f"# {card.name}"]
    if card.description:
        out += ["", card.description]
    facts = [
        f"- Type: {card.type}",
        f"- Namespace: {card.namespace}",
        f"- Kind: {card.kind} ({card.engine})",
        f"- State: {card.state}",
        f"- Authority: {card.authority}",
        f"- Owner: {card.owner}",
    ]
    if card.mode is not None:
        facts += _mode_lines(card.mode)
    if card.quality_tier is not None:
        facts.append(f"- Quality tier: {card.quality_tier}")
    if card.documents_withheld:  # some of the copies may be hidden from the caller
        facts.append("- Documents: withheld")
    elif card.documents is not None:
        facts.append(f"- Documents: {card.documents}")
    if card.tags:
        facts.append(f"- Tags: {', '.join(card.tags)}")
    if card.lifecycle is not None and card.lifecycle.archived_on is not None:
        preferred = f"; use instead: {', '.join(card.lifecycle.preferred)}"
        facts.append(
            f"- Lifecycle: {card.lifecycle.status} from {card.lifecycle.archived_on.isoformat()}"
            + (preferred if card.lifecycle.preferred else "")
        )
    out += ["", *facts]
    out += _section("Clocks", _clock_lines(card.clocks) if card.clocks is not None else ())
    out += _section("Facets", (f"- `{prefix}`" for prefix in card.facet_prefixes))
    out += _section("Items", map(_item_line, card.items))
    out += _section(
        "Data sets", (f"- {d.name}: mode {rung_text(d.mode.computed)}" for d in card.data_sets)
    )
    out += _section("Examples", (line for e in card.examples for line in _example_lines(e)))
    if card.probe is not None:
        verdict = "failing" if card.probe.failing else "passing"
        probe = [f"- Last run {card.probe.ran_at.isoformat()}: {verdict}"]
        probe += map(_result_line, card.probe.examples)
        ranks = [r.card_rank for r in card.probe.examples if r.card_rank is not None]
        if ranks:
            probe.append(f"- Hit@1 on the examples: {ranks.count(1)} of {len(ranks)}")
        if card.missing_fields:
            probe.append(f"- Fields missing: {', '.join(card.missing_fields)}")
        out += _section("Probe", probe)
    if card.live is not None:
        out += _live_lines(card.live)
    if card.composite is not None:
        out += _composite_lines(card.composite)
    return "\n".join(out) + "\n"
