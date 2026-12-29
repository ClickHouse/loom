"""Distinguish graph labels from complete lines shown in dispatch diagnostics."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

Row = dict[str, Any]
GRAPH_OPS = frozenset({"callers", "callees", "impact", "verify"})

# A label can name a file and line without showing source. Recognize only the
# known fields so a new excerpt or a mixed answer cannot manufacture a zero.
_COMMON = (
    "repo namespace as_of trace_run_id audience registrations registrations_more "
    "boundaries boundaries_more"
)
_WALK = (
    "counts_floor unresolved_calls ambiguous_calls epistemic causes by_hop_counts "
    "truncated resolved_by note"
)
_EDGES = (
    _WALK + " edges defaults seed seed_symbols ambiguous candidates dispatch_seeds candidate_sites"
)
_IMPACT = _WALK + (
    " impacted_symbols impacted_tests co_change_files blast_radius_score touched_symbols "
    "touched_source_left_out co_change_missing paths_seen owners reverts verdict"
)
_VERIFY = "verdict reason explanation evidence floors index_verdict"
_ROWS = {
    "edges": "edge_kind from_symbol to_symbol from_symbol_id to_symbol_id path line "
    "tier confidence via_override via resolved",
    "registrations": "text role key container path line",
    "dispatch_seeds": "symbol via",
    "impacted_symbols": "qualified_name path hop tier via",
    "impacted_tests": "test_path why evidence run run_unknown must_run links_to hop callers "
    "via confidence src_path callees named_for",
    "co_change_files": "path prs",
    "owners": "author share prs reviews last_merged_at via",
    "reverts": "pr_number title merged_at",
    "evidence": "from to path line tier subject body_chars",
}
_METADATA = {
    "as_of": "commit stale repo namespace",
    "by_hop_counts": "1 2 3",
    "floors": "edges_are_name_matched treesitter_drops_ambiguous_callers visited_symbols "
    "depth exhausted epistemic causes",
}


def _label(name: str, value: object) -> None:
    if name in ("causes", "candidates", "seed_symbols", "links_to"):
        if isinstance(value, list) and all(isinstance(item, str) for item in value):
            return
    elif type(value) in (bool, int, float, str):
        return
    raise ValueError("unmeasured graph content")


def _labels(row: Row, fields: str) -> None:
    if not isinstance(row, dict) or set(row).difference(fields.split()):
        raise ValueError("unknown graph row")
    for name, value in row.items():
        _label(name, value)


def direct_read(args: Row, *sources: Row) -> None:
    """Only direct graph reads at the indexed head have one source scope."""
    other = {
        "files",
        "diff",
        "new_side_sha",
        "repo_group",
        "contexts",
        "summary_only",
        "at_commit",
        "presence",
        "pull_request",
    }
    if any(args.get(k) for k in ("commit", "indexed_commit", "as_of", "head")) or any(
        v and (k.startswith(("pr_", "working_", "overlay")) or k in other)
        for source in (args, *sources)
        for k, v in source.items()
    ):
        raise ValueError("mixed graph scope")


def graph_reply(op: str, args: Row, data: Row) -> None:
    direct_read(args, data)
    if data.get("ambiguous"):
        raise ValueError("ambiguous graph seed")
    if op == "verify":
        if args.get("kind") not in ("unused", "calls", "reaches") or data.get("verdict") not in (
            "confirmed",
            "refuted",
            "not_established",
        ):
            raise ValueError("unsupported verification")
        fields, required = _VERIFY, {"evidence"}
    elif op == "impact":
        fields, required = _IMPACT, {"impacted_symbols", "impacted_tests", "co_change_files"}
    else:
        fields, required = _EDGES, {"edges"}
    if not required <= data.keys() or set(data).difference(fields.split(), _COMMON.split()):
        raise ValueError("unrecognized graph reply")
    for name, value in data.items():
        if name == "boundaries":
            continue
        if name in _ROWS:
            if not isinstance(value, list):
                raise ValueError("expected graph rows")
            for row in value:
                if not row:
                    raise ValueError("empty graph row")
                _labels(row, _ROWS[name])
                if name == "evidence" and not (
                    row.get("path") and ("from" in row or "subject" in row)
                ):
                    raise ValueError("unrecognized verification evidence")
        elif name == "defaults":
            # The transport hoists a common tier out of the edge list.
            if (
                not isinstance(value, dict)
                or set(value) != {"tier"}
                or not isinstance(value["tier"], str)
                or not value["tier"]
            ):
                raise ValueError("unrecognized graph defaults")
        elif name in _METADATA:
            _labels(value, _METADATA[name])
        elif name in ("paths_seen", "touched_symbols", "co_change_missing"):
            if value != []:
                raise ValueError("diff-shaped impact")
        elif name == "candidate_sites":
            if value.get("groups", []) != [] or value.get("by_reason", {}) != {}:
                raise ValueError("unmeasured candidate groups")
            _labels(
                {k: v for k, v in value.items() if k not in ("groups", "by_reason")},
                "epistemic total returned truncated read_capped note",
            )
        else:
            _label(name, value)


_GAPS = {
    "conflicting_targets",
    "unresolved",
    "weak_binding",
    "source_unverified",
    "invocation_unverified",
}
_DISPATCH = {"dynamic_import", "reflection", "keyed_dispatch", "computed_call"}


def boundary_lines(data: Row, *, flow: bool = False) -> Iterator[Row]:
    """A gap points to a site. Only a dispatch snippet can deliver a source line."""
    rows = data.get("boundaries", [])
    if not isinstance(rows, list) or len(rows) > 8:
        raise ValueError("expected boundary list")
    for row in rows:
        _labels(row, "owner path line form key snippet")
        if not all(isinstance(row[k], str) and row[k] for k in ("owner", "path")) or (
            type(row["line"]) is not int or row["line"] < 1
        ):
            raise ValueError("missing boundary location")
        if flow and row["form"] in _GAPS and "snippet" not in row and "key" not in row:
            continue
        # The server clips at 200 characters. _record checks even a 200-character
        # snippet against the complete line, preserving the original indentation.
        text = row["snippet"]
        if (
            row["form"] not in _DISPATCH
            or not isinstance(row.get("key", ""), str)
            or not isinstance(text, str)
            or not text.strip()
            or "\n" in text
            or "\r" in text
            or len(text) > 200
        ):
            raise ValueError("invalid boundary snippet")
        yield row
