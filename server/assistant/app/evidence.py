"""Validate citations against structured results delivered during this answer."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Final

from server.assistant.api.models import AssistantCitation
from server.assistant.app import citations as names
from server.assistant.app.tools import Receipt
from server.assistant.domain import live_cites, quotes
from server.assistant.domain import support as rule
from server.assistant.domain.citation_fields import SNIPPET_CHARS, display_fields
from server.assistant.domain.citations import Citation, parse, section_path
from server.assistant.domain.corrections import REASON_TEXT, Failure
from server.assistant.domain.feedback import MAX_CITED_ITEMS, CitedItem
from server.llm.agent import CitationSpan
from server.observability import metrics
from server.observability.event_args import project_result
from server.operations.toolsets import ASSISTANT_CITABLE_OPS, ASSISTANT_NO_NAMESPACE_DATA_OPS

log = logging.getLogger(__name__)


def support(
    text: str,
    receipts: list[Receipt],
    citations: list[AssistantCitation],
    *,
    unknown_names: list[str] | None = None,
) -> str:
    rows = []
    # A refusal answered as a call's result read nothing (`Receipt.refused`).
    for receipt in (r for r in receipts if not r.refused):
        projected = project_result(receipt.result, op_name=receipt.op)
        rows.append(
            rule.CallRow(receipt.op, projected.get("out_found", ""), projected.get("out_hits", ""))
        )
    return rule.support_of(
        [rule.VERIFIED if c.verified else rule.UNREAD for c in citations],
        text=text,
        calls=rule.derive(rows),
        citable=ASSISTANT_CITABLE_OPS,
        no_data=ASSISTANT_NO_NAMESPACE_DATA_OPS,
        unknown_names=unknown_names,
    )


# Only structured result containers are walked. Text, snippets, arbitrary records
# and memory values cannot fabricate a second source by containing JSON or a citation.
_CONTAINERS = frozenset(
    {
        "results",
        "rows",
        "hits",
        "definitions",
        "memories",
        "sections",
        "listed",
        "lines",
        "memory",
        "document",
        "unit",
        "data",
    }
)


def _nodes(value: Any) -> Iterator[dict[str, Any]]:
    if isinstance(value, dict):
        yield value
        for key in _CONTAINERS & value.keys():
            yield from _nodes(value[key])
    elif isinstance(value, list):
        for item in value:
            yield from _nodes(item)


def _candidates(citation: Citation, receipt: Receipt) -> Iterator[tuple[dict[str, Any], bool]]:
    """Each item of `receipt`'s result that names `citation`'s source, with whether it
    returned the cited section (always, for a citation that names none): the
    `memory.history` rows of its version, the statement's result, the document a
    `knowledge.get` read, else each walked node (a memory, a search hit, a grep line, a
    code unit)."""
    result, op = receipt.result, receipt.op
    if citation.kind == "memory" and op == "memory.history":
        rows = result.get("rows")
        if receipt.arguments.get("memory_key") != citation.key or not isinstance(rows, list):
            return
        for row in rows:
            if (
                isinstance(row, dict)
                and "value" in row
                and row.get("redacted_at") is None
                and str(row.get("version_text") or row.get("version")) == citation.version
            ):
                yield row, True
        return
    if citation.kind == "sql":
        if (
            op == "insights.query"
            and citation.sql.strip() == str(receipt.arguments.get("sql", "")).strip()
        ):
            yield result, True
        return
    for node in _nodes(result):
        if citation.kind == "memory" and op in (
            "memory.search",
            "memory.get",
            "memory.list",
            "memory.inspect",
        ):
            key = node.get("memory_key", node.get("key"))
            if op == "memory.get" and node is result and result.get("found"):
                key = key or result.get("canonical_key") or receipt.arguments.get("memory_key")
            version = node.get("version_text") or node.get("version")
            if key == citation.key and str(version) == citation.version:
                yield node, True
        if citation.kind == "doc" and op in ("knowledge.search", "knowledge.get"):
            if op == "knowledge.get" and result.get("found") is not True:
                continue
            if node.get("source_uri", result.get("source_uri")) == citation.source_uri:
                if citation.revision and str(node.get("revision")) != citation.revision:
                    continue
                section = node.get("section", node.get("heading_path", ""))
                if isinstance(section, list):
                    section = " > ".join(map(str, section))
                held = not citation.section or section_path(str(section)) == citation.section
                # A read's sections carry no fields of their document: its result does.
                yield (result if op == "knowledge.get" else node), held
        # A grep line carries no section and no revision: it verifies a citation of the
        # document alone.
        if citation.kind == "doc" and op == "knowledge.grep":
            if node.get("source_uri") == citation.source_uri and not citation.revision:
                yield node, not citation.section
        if citation.kind == "code" and op in ("code.symbol", "code.search"):
            if node.get("path") == citation.path:
                line = int(citation.text.rsplit(":", 1)[-1][:-1])
                start, end, body = node.get("start_line"), node.get("end_line"), node.get("body")
                # Cards and skeletons retain source bounds for code the answer did not read.
                if (
                    node.get("elided", False) is not False
                    or node.get("granularity", "unit") not in ("unit", "file")
                    or node.get("kind") == "class_skeleton"
                    or not isinstance(body, str)
                    or not body.strip()
                ):
                    continue
                if (
                    type(start) is int
                    and type(end) is int
                    and 0 < start <= line <= end
                    and len(body.splitlines()) == end - start + 1
                ):
                    yield node, True


@dataclass(frozen=True)
class Match:
    """What a citation matched: the failure that leaves it unverified (None once it
    verified), the receipt and the item of it that verified it (the item holding its
    quote, when it has one), and a verified help citation's page and section anchor."""

    failure: Failure | None
    receipt: Receipt | None = None
    node: dict[str, Any] | None = None
    help: tuple[str, str] | None = None


def _live_call(
    citation: Citation, receipts: Sequence[Receipt]
) -> tuple[Receipt, dict[str, Any]] | Failure:
    """The one call of the answer's `live.query` receipts that answered (`ok` or `partial`)
    under a receipt digest starting with the cited one, with its receipt; else why none."""
    pool = [
        (receipt, call)
        for receipt in receipts
        if receipt.op == "live.query"
        for call in live_cites.calls(receipt.result)
        if live_cites.succeeded(call)
    ]
    hit = live_cites.find([call for _, call in pool], citation.digest)
    if hit is None:
        ran = any(live_cites.digest(call).startswith(citation.digest) for _, call in pool)
        return "live_ambiguous" if ran else "live_not_run"
    return next((receipt, call) for receipt, call in pool if call is hit)


def match(
    citation: Citation,
    receipts: Sequence[Receipt],
    *,
    require_quotes: bool,
    folded: dict[int, str] | None = None,
) -> Match:
    """What verifies `citation` among `receipts`, or the failure that leaves it unverified:
    a help citation by its page (`_help`), a live citation by the one call its digest
    names, any other by the items naming its source that returned its section
    (`_candidates`). A quote must be in the text of the item it is checked against (a
    live call's rows), and the first item holding it is the one matched; with
    `require_quotes` a doc, memory or live citation without one fails. `folded` keeps each
    item's folded text across the citations of one check."""
    if citation.kind == "help":
        source = _help(citation, receipts)
        return Match(None, help=source) if source else Match("not_read")
    text_of: Callable[[Mapping[str, Any]], str]
    if citation.kind == "live":
        call = _live_call(citation, receipts)
        if isinstance(call, str):
            return Match(call)
        held, text_of = [call], quotes.call_text
    else:
        found = [(r, node, ok) for r in receipts for node, ok in _candidates(citation, r)]
        if not found:
            return Match("not_read")
        held, text_of = [(r, node) for r, node, ok in found if ok], quotes.read_text
        if not held:
            return Match("section_not_returned")
    if citation.quote:
        if not quotes.quote_fits(citation.quote):
            return Match("quote_length")
        wanted, texts = quotes.fold(citation.quote), {} if folded is None else folded
        for receipt, node in held:
            if id(node) not in texts:
                texts[id(node)] = quotes.fold(text_of(node))
            if wanted in texts[id(node)]:
                return Match(None, receipt, node)
        return Match("quote_not_found")
    if require_quotes and citation.kind in quotes.QUOTED_KINDS:
        return Match("quote_required")
    return Match(None, *held[0])


def _matching_node(citation: Citation, receipt: Receipt) -> dict[str, Any] | None:
    """The item of `receipt`'s result that verifies `citation`, the one holding its quote
    when it has one; None when it verifies none, and for a help citation."""
    return match(citation, [receipt], require_quotes=False).node


def _whole(value: Any, default: int) -> int:
    """`value` as an integer; `default` when it is none or not an integer."""
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def cited_items(text: str, receipts: list[Receipt], *, home: str) -> tuple[CitedItem, ...]:
    """The memory and document citations of `text` that a receipt verifies, one item per
    (kind, namespace, key, version), at most MAX_CITED_ITEMS, in citation order. A
    document's revision comes from the citation, else from the node that verified it, and
    its `doc_id` only from a `knowledge.get` read; a memory's version from the citation.
    A version or revision that is no integer reads as 0, unknown. An item is `quoted` when
    a citation of it carried a quote: the node that verified it holds the quote."""
    items: dict[tuple[str, str, str, int], CitedItem] = {}
    for citation in parse(text):
        if citation.kind not in ("memory", "doc"):
            continue
        for receipt in receipts:
            node = _matching_node(citation, receipt)
            if node is None:
                continue
            ns = str(node.get("namespace") or receipt.arguments.get("namespace") or home)
            quoted = bool(citation.quote)
            if citation.kind == "memory":
                version = _whole(citation.version, 0)
                item = CitedItem("memory", ns, citation.key, version, -1, True, quoted=quoted)
            else:
                revision = _whole(citation.revision or node.get("revision"), 0)
                doc_id = str(node.get("doc_id") or "") if receipt.op == "knowledge.get" else ""
                chunk = _whole(node.get("chunk_idx", -1), -1)
                item = CitedItem(
                    "document", ns, citation.source_uri, revision, chunk, True, doc_id, quoted
                )
            key = (item.kind, item.namespace, item.item_key, item.version)
            held = items.setdefault(key, item)
            if quoted and not held.quoted:
                # A later citation of the item quoted it: the first one's fields stay.
                items[key] = replace(held, quoted=True)
            break
        if len(items) == MAX_CITED_ITEMS:
            break
    return tuple(items.values())


def _help(citation: Citation, receipts: Sequence[Receipt]) -> tuple[str, str] | None:
    path = citation.path.removeprefix("docs/")
    candidates: dict[tuple[str, ...], str] = {}
    without_title: dict[tuple[str, ...], str] = {}
    for receipt in receipts:
        result = receipt.result
        if receipt.op != "help.get" or not result.get("found") or result.get("path") != path:
            continue
        if not isinstance(result.get("text"), str) or not result["text"].strip():
            continue
        if not citation.section:
            return path, ""
        nodes = [result]
        if (
            result.get("truncated") is False
            and not receipt.arguments.get("offset", 0)
            and not receipt.arguments.get("section")
            and not receipt.arguments.get("anchor")
        ):
            nodes.extend(result.get("sections", []))
        for node in nodes:
            section = section_path(str(node.get("section", "")))
            anchor = node.get("anchor")
            if section and isinstance(anchor, str) and anchor:
                candidates.setdefault(section, anchor)
                title = section_path(str(result.get("title", "")))
                if title and section[: len(title)] == title:
                    without_title.setdefault(section[len(title) :], anchor)
    exact = candidates.get(citation.section) or without_title.get(citation.section)
    if exact is not None:
        return path, exact
    matches = [
        anchor
        for section, anchor in candidates.items()
        if section[-len(citation.section) :] == citation.section
    ]
    return (path, matches[0]) if len(matches) == 1 else None


def _live_citation(citation: Citation, call: Mapping[str, Any]) -> AssistantCitation:
    """A verified live citation: what the call it names answered, never its rows."""
    op = str(call.get("op") or "")
    source = call.get("source")
    return AssistantCitation(
        kind="live",
        text=citation.text,
        verified=True,
        quote=citation.quote,
        ref=op,
        namespace=op.split("/", 1)[0],
        operation=op,
        parameter_digest=str(call.get("operation_digest") or ""),
        fetched_at=call.get("as_of"),
        row_count=call.get("row_count"),
        source=str(source.get("name") or "") if isinstance(source, dict) else "",
        complete=call.get("status") == "ok" and not call.get("truncated") and not call.get("cut"),
    )


def _cited_text(span: CitationSpan) -> str | None:
    """The read text of the blocks the span cites, when it names the address of a result
    its request sent, a block range inside it, and text those blocks hold; else None."""
    result = span.result
    if (
        result is None
        or span.source != result.source
        or not 0 <= span.start_block < span.end_block <= len(result.blocks)
    ):
        return None
    cited = "".join(result.blocks[span.start_block : span.end_block])
    return cited if quotes.quote_in(span.cited_text, cited) else None


def _span_checks(spans: Sequence[CitationSpan], run_id: str) -> tuple[set[str], dict[str, str]]:
    """The markers whose provider citation span failed its check ('' for a span that names
    no result of its request), and for each other marker the read text its first span
    cites."""
    failed: set[str] = set()
    quoted: dict[str, str] = {}
    for position, span in enumerate(spans):
        marker = span.result.marker if span.result else ""
        cited = _cited_text(span)
        if cited is None:
            log.debug("assistant citation span failed: run=%s index=%s", run_id, position)
            failed.add(marker)
        else:
            quoted.setdefault(marker, cited)
    return failed, quoted


def _verified(
    text: str,
    receipts: list[Receipt],
    spans: Sequence[CitationSpan],
    *,
    require_quotes: bool,
    run_id: str,
) -> list[tuple[AssistantCitation, Failure | None]]:
    """Each citation in `text` as checked (`match`), with the failure that left it
    unverified, None for one that verified. A citation whose provider span failed is
    unverified whatever it matched, and a span that names no result of its request adds
    an unverified `[doc:]` citation."""
    failed, quoted = _span_checks(spans, run_id)
    folded: dict[int, str] = {}
    out: list[tuple[AssistantCitation, Failure | None]] = []
    for citation in parse(text):
        found = match(citation, receipts, require_quotes=require_quotes, folded=folded)
        failure: Failure | None = "span_not_found" if citation.text in failed else found.failure
        if failure is not None:
            cited = AssistantCitation(
                kind=citation.kind,
                text=citation.text,
                quote=citation.quote,
                ref=citation.ref,
                reason=REASON_TEXT[failure],
            )
        elif citation.kind == "live" and found.node is not None:
            cited = _live_citation(citation, found.node)
        elif found.help is not None:
            path, anchor = found.help
            cited = AssistantCitation(
                kind="help", text=citation.text, verified=True, ref=path, anchor=anchor
            )
        else:
            assert found.receipt is not None and found.node is not None
            receipt = found.receipt
            fields = display_fields(receipt.op, found.node, receipt.result, receipt.arguments)
            if citation.text in quoted:
                fields["snippet"] = _snippet(quoted[citation.text])
            cited = AssistantCitation(
                kind=citation.kind,
                text=citation.text,
                verified=True,
                quote=citation.quote,
                ref=citation.ref,
                **fields,
            )
        out.append((cited, failure))
    if "" in failed:
        unnamed = AssistantCitation(kind="doc", text="[doc:]", reason=REASON_TEXT["span_not_found"])
        out.append((unnamed, "span_not_found"))
    return out


def verify(
    text: str,
    receipts: list[Receipt],
    spans: Sequence[CitationSpan] = (),
    *,
    run_id: str = "",
    require_quotes: bool = False,
) -> list[AssistantCitation]:
    """Each citation in `text`, verified when one of `receipts` holds what it names (and
    its quote, when it carries one), with the display fields of the item it matched; an
    unverified or help citation carries none, and an unverified one says why.

    Each provider citation span in `spans` is checked as well. A span that fails marks the
    citation of its result's marker unverified, and one that names no result of its
    request adds an unverified `[doc:]` citation. A span that holds gives its citation
    the read text of the blocks it cites as its snippet, never the provider's quote,
    which only has to fold to a part of them."""
    pairs = _verified(text, receipts, spans, require_quotes=require_quotes, run_id=run_id)
    return [cited for cited, _ in pairs]


# What a quote check found, by the failure it ended in.
_QUOTE_RESULTS: Final[Mapping[Failure, str]] = {
    "quote_not_found": "not_found",
    "quote_length": "length",
    "quote_required": "required",
}


@dataclass(frozen=True)
class Checked:
    """One check of an answer's text: its citations as checked, the text and failure of
    each one that failed, in text order, the names it writes that this build neither
    serves nor documents, and its quote checks by result (`found`, `not_found`, `length`,
    `required`)."""

    citations: list[AssistantCitation]
    failures: list[tuple[str, Failure]]
    unknown_names: list[str]
    quote_results: dict[str, int]

    @property
    def ok(self) -> bool:
        return not self.failures and not self.unknown_names


async def check(
    text: str,
    receipts: list[Receipt],
    spans: Sequence[CitationSpan] = (),
    *,
    require_quotes: bool,
    run_id: str = "",
) -> Checked:
    """`text`'s citations checked against `receipts` and `spans` (`verify`) and its
    unknown names, with each quote check counted in `loom.assistant.quote_checks`."""
    pairs = _verified(text, receipts, spans, require_quotes=require_quotes, run_id=run_id)
    results: dict[str, int] = {}
    for cited, failure in pairs:
        result = _QUOTE_RESULTS.get(failure) if failure else "found" if cited.quote else None
        if result is not None:
            results[result] = results.get(result, 0) + 1
            metrics.record_quote_check(result)
    return Checked(
        citations=[cited for cited, _ in pairs],
        failures=[(cited.text, failure) for cited, failure in pairs if failure is not None],
        unknown_names=await names.unknown_names(text),
        quote_results=results,
    )


def _snippet(cited: str) -> str:
    return " ".join(cited.split())[:SNIPPET_CHARS]
