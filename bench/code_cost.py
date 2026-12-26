"""Measure paired code-assistant costs offline, including failed fixes and idle sessions."""

from __future__ import annotations

import argparse
import json
import math
import re
import statistics
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

from bench.client_receipts import CLIENT_NAME
from bench.issue_fix_timeline import read

Row = dict[str, Any]
ARMS = {
    "A": "plain",
    "B": "code on demand",
    "C": "code on demand with pointers",
    "D": "full plugin",
    "E": "read-only comparator",
    "F": "candidate",
}
MCP_PREFIX = r"mcp__[A-Za-z0-9_.-]+__"
FIXED = ("model", "client", "revision", "cache_policy", "instructions", "oracle")
USAGE = ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens", "output_tokens")
MEASURES = (
    "dollars",
    "server_dollars",
    "child_dollars",
    "task_dollars",
    "elapsed_seconds",
    "wall_seconds",
    "answered_requests",
    *USAGE,
    "first_correct_seconds",
    "schema_tokens_estimate",
    "hook_tokens_estimate",
    "rereads",
)


def overlaps(events: list[Row]) -> int:
    """Count a local read once if it overlaps an earlier delivered range of the same blob."""
    ranges: dict[tuple[str, ...], list[tuple[int, int]]] = defaultdict(list)
    count = 0
    for event in events:
        if event["kind"] == "reset":
            ranges.clear()
            continue
        key = tuple(event[k] for k in ("repo", "revision", "path", "blob"))
        start, end = event["start"], event["end"]
        if not all(key) or type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("incomplete source identity or range")
        if event["kind"] == "delivered":
            ranges[key].append((start, end))
        elif event["kind"] == "read":
            count += any(start <= hi and lo <= end for lo, hi in ranges[key])
        else:
            raise ValueError("expected delivered, read or reset")
    return count


def receipt(events: Iterable[Row], context: Row) -> Row:
    """Read the client stream. Keep names and counts only, never prompts, arguments or results."""
    result: Row = {}
    tools = plugins = None
    messages: set[str] = set()
    calls: dict[str, str] = {}
    pending: set[str] = set()
    complete = True
    initialized = False
    session_id = None
    for event in events:
        if (
            not isinstance(event, dict)
            or not isinstance(event.get("type"), str)
            or not event["type"]
        ):
            complete = False
            continue
        if session := event.get("session_id"):
            if session_id and session != session_id:
                raise ValueError("receipt needs one client session")
            session_id = session
        if event.get("type") == "system" and event.get("subtype") == "init":
            if initialized or messages or result:
                raise ValueError("receipt needs one client session")
            initialized = True
            names = event.get("tools")
            if isinstance(names, list) and all(isinstance(t, str) and t.strip() for t in names):
                tools = names
            else:
                complete = False
            if isinstance(event.get("plugins"), list):
                names = event["plugins"]
                if all(
                    isinstance(p, dict) and isinstance(p.get("name"), str) and p["name"].strip()
                    for p in names
                ):
                    plugins = [p["name"] for p in names]
                else:
                    complete = False
        elif event.get("type") == "assistant":
            if result:
                raise ValueError("assistant message after result")
            message = event.get("message")
            if not isinstance(message, dict) or not isinstance(message.get("content"), list):
                complete = False
                continue
            if isinstance(message.get("id"), str) and message["id"]:
                messages.add(message["id"])
            else:
                complete = False
            for block in message.get("content") or []:
                if (
                    not isinstance(block, dict)
                    or not isinstance(block.get("type"), str)
                    or not block["type"]
                ):
                    complete = False
                    continue
                if block.get("type") == "tool_use":
                    key = block.get("id")
                    if (
                        not isinstance(key, str)
                        or not key
                        or key in calls
                        or not isinstance(block.get("name"), str)
                        or not block["name"].strip()
                    ):
                        complete = False
                        continue
                    calls[key] = block["name"]
                    pending.add(key)
        elif event.get("type") == "user":
            if result or not isinstance(event.get("message"), dict):
                complete = False
                continue
            content = event["message"].get("content")
            if not isinstance(content, (str, list)):
                complete = False
                continue
            for block in content if isinstance(content, list) else []:
                if (
                    not isinstance(block, dict)
                    or not isinstance(block.get("type"), str)
                    or not block["type"]
                ):
                    complete = False
                    continue
                if block.get("type") == "tool_result":
                    key = block.get("tool_use_id")
                    if not isinstance(key, str) or key not in pending:
                        complete = False
                    else:
                        pending.remove(key)
        elif event.get("type") == "result":
            if result:
                raise ValueError("multiple session results")
            result = event
    complete = complete and initialized and bool(messages) and not pending
    usage = result.get("usage", {})
    if not isinstance(usage, dict):
        usage = {}
        complete = False
    counts = {}
    for key in USAGE:
        value = usage.get(key)
        if value is not None and (type(value) is not int or value < 0):
            complete = False
            value = None
        counts[key] = value
    price = result.get("total_cost_usd")
    if price is not None and (
        type(price) not in (int, float) or price < 0 or not math.isfinite(price)
    ):
        price = None
        complete = False
    spans = context.get("spans")
    return {
        **{k: context[k] for k in ("arm", "task", "repetition", *FIXED)},
        **{
            k: context.get(k)
            for k in (
                "resolved",
                "long",
                "multi_file",
                "known_site",
                "wall_seconds",
                "server_dollars",
                "schema_tokens_estimate",
                "hook_tokens_estimate",
                "first_correct_seconds",
                "pointers_delivered",
                "hooks",
                "version",
                "tool_prefix",
            )
        },
        "listed": tools,
        "plugins": plugins,
        "tool_calls": dict(Counter(calls.values())),
        "stream_complete": bool(result) and complete,
        "dollars": price,
        "answered_requests": len(messages) if complete and result else None,
        "rereads": overlaps(spans) if spans is not None else None,
        **counts,
    }


def ratio(a: float, b: float) -> float | None:
    return a / b if b else None


def _loom_code(tool: str) -> bool:
    return tool.startswith(
        ("loom_code_", "mcp__loom__loom_code_", "mcp__plugin_clickhouse-loom_loom__loom_code_")
    )


def _server_tool(prefix: object, names: Iterable[str]) -> bool:
    """A saved receipt needs the same server prefix as the launcher and a tool after it."""
    if not isinstance(prefix, str) or re.fullmatch(MCP_PREFIX, prefix) is None:
        return False
    return any(
        name.startswith(prefix) and name != prefix and CLIENT_NAME.fullmatch(name) for name in names
    )


def _called_tools(row: Row) -> set[str]:
    return {name for name, count in row["tool_calls"].items() if type(count) is int and count > 0}


def stats(rows: list[Row]) -> Row:
    out: Row = {"sessions": len(rows)}
    graded = [r for r in rows if r.get("resolved") is not None]
    solved = sum(bool(r["resolved"]) for r in graded)
    out.update(graded=len(graded), solved=solved, solve_rate=ratio(solved, len(graded)))
    out["ungraded"] = len(rows) - len(graded)
    out["failed"] = len(graded) - solved
    out["states"] = dict(Counter(r["state"] for r in rows if r.get("state")))
    for k in MEASURES:
        values = [r[k] for r in rows if r.get(k) is not None]
        if any(type(v) not in (int, float) or not math.isfinite(v) or v < 0 for v in values):
            raise ValueError(f"invalid {k}")
        out[k] = {
            "known": len(values),
            "sum_known": sum(values) if values else None,
            "sum": sum(values) if rows and len(values) == len(rows) else None,
            "median_known": statistics.median(values) if values else None,
        }
    out["client_dollars_per_solve"] = (
        ratio(sum(r["dollars"] for r in graded), solved)
        if all(r.get("dollars") is not None for r in graded)
        else None
    )
    for metric in ("task_dollars", "elapsed_seconds"):
        out[metric + "_per_solve"] = (
            ratio(sum(r[metric] for r in graded), solved)
            if all(r.get(metric) is not None for r in graded)
            else None
        )
    cost, requests = out["dollars"]["sum"], out["answered_requests"]["sum"]
    out["client_dollars_per_request"] = ratio(cost, requests) if cost is not None else None
    streams = [(r, _called_tools(r)) for r in rows if r.get("stream_complete")]
    out["no_calls"] = sum(not calls for _, calls in streams)
    out["external_tool_sessions"] = sum(
        _server_tool(r.get("tool_prefix"), calls) for r, calls in streams
    )
    out["observed_streams"] = len(streams)
    out["pointer_only"] = sum(
        bool(r.get("pointers_delivered")) and not any(_loom_code(tool) for tool in calls)
        for r, calls in streams
    )
    return out


def contrast(pairs: list[tuple[Row, Row]]) -> Row:
    priced = [
        (a, b) for a, b in pairs if a.get("dollars") is not None and b.get("dollars") is not None
    ]
    deltas = [b["dollars"] / a["dollars"] - 1 for a, b in priced if a["dollars"]]
    baseline, candidate = (stats([p[i] for p in pairs]) for i in (0, 1))
    a, b = baseline["dollars"]["sum"], candidate["dollars"]["sum"]
    return {
        "pairs": len(pairs),
        "priced": len(priced),
        "dearer": sum(b["dollars"] > a["dollars"] for a, b in priced),
        "relative_pairs": len(deltas),
        "median_change": statistics.median(deltas) if deltas else None,
        "pooled_change": b / a - 1 if a and b is not None else None,
        "baseline": baseline,
        "candidate": candidate,
    }


def treatment(pairs: list[tuple[Row, Row]]) -> Row:
    """Count nonconforming sessions without selecting pairs by actual tool use."""
    reasons: Counter[str] = Counter()
    for a, b in pairs:
        if {a["arm"], b["arm"]} == {"B", "C"} and any(
            a.get(k) != b.get(k) for k in ("listed", "version", "plugins")
        ):
            reasons["different listings"] += 1
        for row in (a, b):
            if row.get("index_verified") is False:
                reasons["index changed or unavailable"] += 1
            calls = _called_tools(row)
            if calls & {"Agent", "Task", "collab_tool_call"}:
                reasons["delegation observed"] += 1
            arm, tools, hooks = row["arm"], row.get("listed"), row.get("hooks")
            if (
                not row.get("stream_complete")
                or not isinstance(tools, list)
                or not isinstance(hooks, list)
                or not all(isinstance(v, str) and v for v in [*tools, *hooks])
            ):
                reasons["incomplete trace"] += 1
                continue
            loom = any(_loom_code(tool) for tool in tools)
            pointers = row.get("pointers_delivered")
            if arm in ("A", "B") and (hooks or type(pointers) is not int or pointers != 0):
                reasons["unexpected or unknown hooks"] += 1
            if arm in ("A", "B", "C", "E") and row.get("plugins") is None:
                reasons["unknown plugins"] += 1
            if arm == "A" and (
                row.get("plugins")
                or any(t.startswith(("mcp__", "loom_")) for t in (*tools, *calls))
            ):
                reasons["nonempty baseline"] += 1
            if arm in ("B", "C") and row.get("plugins"):
                reasons["plugin in a code-only arm"] += 1
            if arm in ("B", "C") and any(
                tool.startswith(("mcp__", "loom_")) and not _loom_code(tool)
                for tool in (*tools, *calls)
            ):
                reasons["other server tools in a code-only arm"] += 1
            if any(t.startswith(("mcp__", "loom_")) and t not in tools for t in calls):
                reasons["unlisted server call"] += 1
            if arm in ("B", "C", "D") and not loom:
                reasons["code listing missing"] += 1
            if arm == "C" and (
                set(hooks) != {"pointer"} or type(pointers) is not int or pointers < 0
            ):
                reasons["pointer delivery unknown"] += 1
            if arm == "D" and "clickhouse-loom" not in (row.get("plugins") or []):
                reasons["plugin missing"] += 1
            if arm == "E" and (
                "clickhouse-loom" in (row.get("plugins") or [])
                or "pointer" in hooks
                or pointers
                or any(
                    t.startswith(("loom_", "mcp__loom__", "mcp__plugin_clickhouse-loom_loom__"))
                    for t in (*tools, *calls)
                )
            ):
                reasons["Loom in comparison arm"] += 1
            if arm in ("E", "F") and not _server_tool(row.get("tool_prefix"), tools):
                reasons["comparison tools missing"] += 1
            if arm != "A" and not row.get("version"):
                reasons["version missing"] += 1
    return {"verified": bool(pairs) and not reasons, "exceptions": dict(reasons)}


def _check_controls(by_pair: dict[tuple[str, int], Row]) -> None:
    """A task can have its own checkout and grader. Repetitions share both."""
    fixed: dict[Any, Any] = {}
    for (task, _), cell in by_pair.items():
        for arm, row in cell.items():
            for key in (
                *FIXED,
                "protocol",
                "version",
                "long",
                "multi_file",
                "known_site",
                "tool_prefix",
            ):
                scope = (
                    arm
                    if key in ("version", "tool_prefix")
                    else task
                    if key
                    in ("revision", "instructions", "oracle", "long", "multi_file", "known_site")
                    else None
                )
                value = row.get(key)
                if fixed.setdefault((scope, key), value) != value:
                    raise ValueError(f"experiment controls differ for {key}")


def report(rows: list[Row], left: str, right: str, *, historical: bool = False) -> Row:
    if left == right:
        raise ValueError("choose two distinct arms")
    by_pair: dict[tuple[str, int], Row] = defaultdict(dict)
    for r in rows:
        if r["arm"] not in (left, right):
            continue
        if r.get("resolved") is not None and type(r["resolved"]) is not bool:
            raise ValueError("resolved must be true, false or null")
        cell = by_pair[r["task"], r["repetition"]]
        if r["arm"] in cell:
            raise ValueError("duplicate session")
        cell[r["arm"]] = r
    if not historical:
        _check_controls(by_pair)
    pairs = []
    excluded: Counter[str] = Counter()
    for cell in by_pair.values():
        if len(cell) != 2:
            excluded["unpaired"] += 1
            continue
        a, b = cell[left], cell[right]
        if historical and any(r["state"] != "valid" or r["set_aside"] for r in (a, b)):
            excluded["invalid_or_set_aside"] += 1
            continue
        if not historical and any(not isinstance(a.get(k), str) or not a[k].strip() for k in FIXED):
            raise ValueError("missing experiment controls")
        if any(
            type(a.get(k)) is not bool or type(b.get(k)) is not bool or a[k] != b[k]
            for k in ("long", "multi_file")
        ):
            raise ValueError("missing or mismatched task flags")
        if not historical and any(
            r.get("known_site") is not None and type(r["known_site"]) is not bool for r in (a, b)
        ):
            raise ValueError("known_site must be true, false or null")
        pairs.append((a, b))
    groups = {
        "all": pairs,
        "both_solved": [(a, b) for a, b in pairs if a.get("resolved") and b.get("resolved")],
    }
    for key in ("long", "multi_file"):
        for flag in (True, False):
            groups[("" if flag else "not_") + key] = [p for p in pairs if p[0][key] == flag]
    if not historical:
        for label, value in (
            ("known_site", True),
            ("unknown_site", False),
            ("site_unrecorded", None),
        ):
            groups[label] = [p for p in pairs if p[0].get("known_site") is value]
    return {
        "baseline": left,
        "candidate": right,
        "excluded_pairs": dict(excluded),
        "assigned": None
        if historical
        else {
            arm: stats([cell[arm] for cell in by_pair.values() if arm in cell])
            for arm in (left, right)
        },
        "excluded_costs": ["indexing", "hosting"],
        "historical": historical,
        "treatment": None if historical else treatment(pairs),
        "groups": {key: contrast(group) for key, group in groups.items()},
    }


def timeline() -> list[Row]:
    root = Path(__file__).parent
    load: Callable[[Path, Path], tuple[list[Row], list[Row]]] = read.load
    rows, tasks = load(
        root / "results/issue_fix_timeline_sessions.tsv", root / "issue_fix_timeline/tasks.json"
    )
    flags = {t["id"]: (t["long"], t["multi_file"]) for t in tasks}
    for row in rows:
        row["long"], row["multi_file"] = flags[row["task"]]
        row["resolved"] = bool(row["resolved"]) if row["graded"] else None
    return rows


def _events(stream: Iterable[bytes]) -> Iterable[Row]:
    """A timeout can cut a final event, even partway through a character."""
    for line in stream:
        if not line.strip():
            continue
        try:
            yield json.loads(line)
        except (UnicodeDecodeError, json.JSONDecodeError):
            # Keep the attempt and flag the missing event through receipt's type check.
            yield {}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    sub.add_parser("timeline")
    sub.add_parser("arms")
    pack = sub.add_parser("receipt")
    pack.add_argument("stream", type=Path)
    pack.add_argument("context", type=Path)
    compare = sub.add_parser("compare")
    compare.add_argument("receipts", type=Path)
    compare.add_argument("left", choices=ARMS)
    compare.add_argument("right", choices=ARMS)
    args = parser.parse_args()
    if args.action == "timeline":
        output = report(timeline(), "N", "L", historical=True)
    elif args.action == "arms":
        output = ARMS
    elif args.action == "receipt":
        with args.stream.open("rb") as stream:
            output = receipt(_events(stream), json.loads(args.context.read_text()))
    else:
        rows = [json.loads(line) for line in args.receipts.read_text().splitlines()]
        output = report(rows, args.left, args.right)
    print(json.dumps(output, allow_nan=False))


if __name__ == "__main__":
    main()
