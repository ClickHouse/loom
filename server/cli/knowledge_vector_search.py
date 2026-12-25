"""`loom knowledge vector-search status|set|report`: a namespace's document vector search
method over a running server's `knowledge.vector_search_status` and
`knowledge.vector_search_set` ops, as the token's principal, and the vector scopes past
their method's threshold over `knowledge.vector_search_report`. `set` is a dry run unless
`--apply` is passed: it prints the benchmark's recall beside its time, the estimate for
the namespace and any refusal, and changes nothing. With `--json` each command prints
the op's answer."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from server.cli._client import (
    add_client_options,
    answered_detail,
    connect,
    detail_line,
    post_op,
    refused_for_agent,
)
from server.cli.knowledge_source import _call, _common, _phrase, _principal
from server.core.capacity_class import percent
from server.core.vectors.index.classes import VECTOR_CLASSES
from server.knowledge.domain.vector_search_option import binding_text, no_recommendation, size

REPORT_OP = "knowledge.vector_search_report"

_LABELS = {"brute_force": "Brute force (full scan)", "hnsw": "HNSW index"}
_NO_REFERENCE = (
    "The benchmark has no row at this vector width. Each build checks recall on the "
    "namespace's own chunks before a search uses the index."
)


def register_knowledge_vector_search_cli(ksub: Any) -> None:
    p = ksub.add_parser(
        "vector-search",
        help="A namespace's document vector search method, over a running server.",
    )
    vsub = p.add_subparsers(dest="vector_search_command", required=True)
    p_status = vsub.add_parser(
        "status",
        help="Print the namespace's method, the state of its index, the measured "
        "trade between the two methods and each vector class's default method "
        "(knowledge.vector_search_status).",
    )
    _common(p_status, "The namespace whose documents are searched")
    p_status.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_status.set_defaults(func=_cmd_status)
    p_set = vsub.add_parser(
        "set",
        help="Set the namespace's method. Without --apply it is a dry run: it prints "
        "the trade and any refusal and changes nothing (knowledge.vector_search_set).",
    )
    _common(p_set, "The namespace whose documents are searched")
    p_set.add_argument(
        "method",
        choices=tuple(_LABELS),
        help="brute_force: compares the query with every chunk; highest recall. "
        "hnsw: candidates from a graph index, ranked exactly; approximate, faster on a "
        "large namespace, stores the vectors a second time",
    )
    p_set.add_argument("--apply", action="store_true", help="Set the method")
    p_set.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    p_set.set_defaults(func=_cmd_set)
    p_report = vsub.add_parser(
        "report",
        help="List the vector scopes past their method's report share, or whose graph is "
        "not helping their searches, ranked by their share of the scan CPU "
        "(knowledge.vector_search_report).",
    )
    who = p_report.add_mutually_exclusive_group()
    who.add_argument("--org", default="", help="Default: the token's org")
    who.add_argument(
        "--every-org", action="store_true", help="Every org's scopes; a platform admin's read"
    )
    p_report.add_argument(
        "--class", dest="vector_class", choices=VECTOR_CLASSES, help="Only this class's scopes"
    )
    p_report.add_argument(
        "--page-size", type=int, default=50, help="Scopes a page holds, 1 to 200 (default 50)"
    )
    p_report.add_argument("--cursor", default=None, help="The next_cursor of the page before")
    p_report.add_argument("--all", action="store_true", help="Read every page")
    p_report.add_argument("--json", action="store_true", help="Print the op's answer as JSON")
    add_client_options(p_report)
    p_report.set_defaults(func=_cmd_report)


def reference_line(out: dict[str, Any]) -> str:
    """The benchmark's recall beside its time, for both methods."""
    row = out.get("reference")
    if not row:
        return _NO_REFERENCE
    return (
        f"Benchmark at {row['chunks']:,} chunks of {row['dims']:,} dimensions (synthetic "
        f"vectors): brute force found {round(row['recall_brute_force'] * 1000):,} of every "
        f"1,000 true top-ten results in {row['p95_brute_force_ms']:,.0f} ms; the HNSW index "
        f"found {round(row['recall_hnsw'] * 1000):,} in {row['p95_hnsw_ms']:,.0f} ms "
        "(p95, default search)."
    )


def _trade(out: dict[str, Any]) -> list[str]:
    """The reference line, the estimate for this namespace and whether `hnsw` may be set."""
    cost = out["estimate"]
    minutes = max(1, round(cost["build_seconds"] / 60))
    return [
        reference_line(out),
        f"An HNSW index of this namespace's {out['chunks_live']:,} chunks: about "
        f"{size(cost['storage_bytes'])} more storage, {size(cost['memory_bytes'])} of "
        f"ClickHouse vector index memory, about {minutes:,} min to build.",
        "hnsw may be set." if out["eligible"] else f"hnsw may not be set: {out['refusal']}",
    ]


def _class_defaults(out: dict[str, Any]) -> list[str]:
    """The default method of each vector class, with the tables a `codes_first` default
    reads exactly; no line from a server that does not report them."""
    parts = [
        f"{d['vector_class']} {d['method']}"
        + (f" (exact: {', '.join(d['exact_tables'])})" if d["exact_tables"] else "")
        for d in out.get("class_defaults") or []
    ]
    return ["Class defaults: " + "; ".join(parts)] if parts else []


# How the server counted the loaded bytes; a server one release behind says nothing.
_COUNTED_BY = {"observed": " (observed)", "block_capacity": " (block model)"}


def threshold_line(out: dict[str, Any]) -> list[str]:
    """What the threshold watch last found of the scope: a line while it is past its
    report share, or its graph is not helping; none otherwise."""
    state, not_helping = out.get("threshold_state"), "method_not_helping" in out.get("flags", [])
    if out.get("binding") is None or (state in (None, "clear") and not not_helping):
        return []
    method = out.get("evaluated_method") or out.get("serving") or ""
    text = binding_text(out["binding"], out["share"], method, out.get("filtered_share"))
    recommended = out.get("recommended") or []
    if state in (None, "clear"):
        head = f"not helping: {text}"
    else:
        head = (
            f"threshold {state}{', not helping' if not_helping else ''}: {text}; projected "
            f"p95 {out['projected_p95_ms']:,.0f} ms, {out['cpu_ms_per_search']:,.0f} ms CPU "
            "per search"
        )
    if recommended:
        return [f"{head} (recommended {', '.join(recommended)})"]
    return [f"{head}. {no_recommendation(out.get('scope') or '')}"]


def _show_status(out: dict[str, Any]) -> None:
    lines = [f"Method: {out['method']} ({_LABELS.get(out['method'], out['method'])})"]
    state = f"State: {out['state']}"
    limit = out.get("budget_limit") or ""
    if out["serving"]:
        state += ", serving searches that set only their query"
    elif out["reason"] == "held" and limit:
        state += f", held by {limit}: {out['detail']}"
    elif out["reason"] == "queued" and limit:
        state += f", queued ({limit}): {out['detail']}"
    elif out["reason"]:
        state += f" ({out['reason']}): {out['detail']}"
    lines.append(state)
    if out["method"] == "hnsw":
        lines.append(
            f"Index: {out['embedding_model']}, {out['embedding_dim']:,} dimensions; "
            f"{out['chunks_indexed']:,} of {out['chunks_live']:,} chunks indexed in "
            f"{out['parts']:,} parts, {out['dead_share']:.1%} dead rows; "
            f"{size(out['index_bytes'])} on disk, {size(out['memory_bytes'])} loaded"
            f"{_COUNTED_BY.get(out.get('memory_counted_by') or '', '')}."
        )
        if table := _table_line(out):
            lines.append(table)
        if out["checked_recall"] is not None:
            lines.append(
                f"Checked recall@10 on this namespace's own chunks: {out['checked_recall']:.3f} "
                f"(built {out['built_at'] or 'never'}, verified {out['verified_at'] or 'never'})."
            )
    lines += [_replica_line(r) for r in out.get("replicas") or []]
    lines += threshold_line(out)
    print("\n".join(lines + _trade(out) + _class_defaults(out)))


def _table_line(out: dict[str, Any]) -> str:
    """The index table the namespace's index is in, with its active parts against the
    part budget where the server reports them (to a platform admin); '' when it names
    no table, as a server one release behind does not."""
    table, figures = out.get("table"), out.get("part_budget")
    if not figures:
        return f"Index table: {table}." if table else ""
    held = f"{figures['parts']:,} of {figures['budget']:,} parts"
    if table:
        return f"Index table: {table} ({held})."
    return f"Index table: not placed yet; {figures['table']} holds {held}."


def _replica_line(replica: dict[str, Any]) -> str:
    # One line a replica: the graph serves searches only once every replica holds it.
    if not replica["warm"]:
        return f"Replica {replica['replica']}: cold, searches read the scan."
    took = replica.get("warmup_seconds")
    loaded = f", loaded in {took:,.1f} s after a restart" if took is not None else ""
    return f"Replica {replica['replica']}: warm since {replica['warmed_at']}{loaded}."


def _show_set(out: dict[str, Any]) -> None:
    changed = "set" if out["changed"] else "unchanged"
    print(f"Method: {out['method']} ({changed}); state: {out['state']}.")
    print("\n".join(_trade(out)))


def _show_dry_run(out: dict[str, Any]) -> None:
    print(f"Dry run: nothing changed. The method is {out['method']}; pass --apply to set it.")
    print("\n".join(_trade(out)))


def _cmd_status(args: argparse.Namespace) -> int:
    # With no `show`, `_call` prints the op's answer as JSON.
    show = None if args.json else _show_status
    return _call(args, "knowledge.vector_search_status", {}, show=show)


def _cmd_set(args: argparse.Namespace) -> int:
    # Only `--apply` sends the write. `--json` changes what is printed: with no `show`,
    # `_call` prints the op's answer as JSON.
    body = {"method": args.method, "dry_run": not args.apply}
    show = _show_set if args.apply else _show_dry_run
    return _call(args, "knowledge.vector_search_set", body, show=None if args.json else show)


def _report_state(out: dict[str, Any]) -> list[str]:
    """The line above the report's rows, as the dashboard words it; none for a page with
    rows that is whole."""
    degraded = [str(d) for d in out.get("degraded") or []]

    def noted(effect: str) -> bool:
        return any(d.startswith(f"knowledge: {effect}") for d in degraded)

    lines = []
    if noted("watch_unread"):
        lines.append("Partial: the threshold watch could not be read.")
    elif out.get("last_pass_at") is None:
        lines.append("Not evaluated yet: the threshold watch has not completed a pass.")
    elif noted("watch_stale"):
        lines.append(
            f"Partial: the threshold watch last completed a pass at {out['last_pass_at']}."
        )
    if noted("restricted_unread"):
        lines.append("Partial: the namespaces your organization restricts could not be read.")
    if not lines and not out.get("entries"):
        lines.append(f"No scope is past {percent(out['report_share'])}% of its threshold.")
    return lines


_SCOPE_WORDS = {"": "whole namespace", "mirror": "mirrored sources"}


def _report_rows(rank: int, e: dict[str, Any]) -> list[str]:
    """Three lines of one scope."""
    where = f"{e['org']}/{e.get('label') or e['namespace']}"
    state = e["threshold_state"]
    if e["not_helping"]:
        state += ", not helping"
    text = binding_text(e["binding"], e["share"], e["serving"], e.get("filtered_share"))
    filtered = e.get("filtered_share")
    head = (
        f"{rank:>2}  {e['vector_class']}  {where}  {_SCOPE_WORDS.get(e['scope'], e['scope'])}  "
        f"{e['configured']}→{e['serving']}  {state}  {text}"
    )
    figures = (
        f"      scan CPU {percent(e['scan_cpu_share'])}%; projected p95 "
        f"{e['projected_p95_ms']:,.0f} ms, {e['cpu_ms_per_search']:,.0f} ms CPU per search; "
        f"filtered {'—' if filtered is None else f'{percent(filtered)}%'}"
    )
    recommended = e.get("recommended") or []
    if not recommended:
        return [head, figures, f"      {no_recommendation(e['scope'])}"]
    advice = f"      recommended {', '.join(recommended)}"
    if cost := e.get("cost"):
        minutes = max(1, round(cost["build_seconds"] / 60))
        advice += (
            f" ({recommended[0]}: {size(cost['memory_bytes'])} loaded, about {minutes:,} min "
            "to build)"
        )
    return [head, figures, advice]


def _show_report(out: dict[str, Any]) -> None:
    lines = _report_state(out)
    for rank, e in enumerate(out.get("entries") or [], start=1):
        lines += _report_rows(rank, e)
    print("\n".join(lines))


def _report_page(
    args: argparse.Namespace, token: str, body: dict[str, Any]
) -> dict[str, Any] | None:
    """One page of the report, or None once the refusal is printed."""
    status, out = post_op(args.server_url, REPORT_OP, body, token)
    if status == 0:
        print(f"{REPORT_OP} → no Loom answer: {out.get('detail', '')}", file=sys.stderr)
        return None
    if status != 200:
        line = detail_line(status, _phrase(status), answered_detail(out))
        print(f"{REPORT_OP} → {line}", file=sys.stderr)
        return None
    return out


def _cmd_report(args: argparse.Namespace) -> int:
    # Its own call: `_call` sends a namespace, which the op refuses, and makes one call.
    org: str | None = None
    if args.every_org:
        token, source = connect(args)
        if refused_for_agent(source):
            return 2
    else:
        principal = _principal(args)
        if principal is None:
            return 2
        token, org = principal
    body: dict[str, Any] = {"org": org, "page_size": args.page_size}
    if args.vector_class:
        body["vector_class"] = args.vector_class
    cursor, pages = args.cursor, []
    while True:
        out = _report_page(args, token, body | ({"cursor": cursor} if cursor else {}))
        if out is None:
            return 1
        pages.append(out)
        cursor = out.get("next_cursor")
        if not (args.all and cursor):
            break
    last = pages[-1]
    merged = {
        "entries": [e for page in pages for e in page.get("entries") or []],
        "last_pass_at": last.get("last_pass_at"),
        "report_share": last.get("report_share"),
        "degraded": sorted({str(d) for page in pages for d in page.get("degraded") or []}),
    }
    if args.json:
        print(json.dumps(merged if args.all else last, indent=2, sort_keys=True))
    else:
        _show_report(merged)
    return 0
