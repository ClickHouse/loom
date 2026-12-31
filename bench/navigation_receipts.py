"""Count local tool calls that overlap a code answer in one localization run."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from bench.client_receipts import MixedSessions, Session
from bench.client_spans import Row, Spans, _lines, _text
from bench.graph_spans import GRAPH_OPS


def pin(checkout: Path) -> str:
    return subprocess.run(
        ["git", "--no-lazy-fetch", "rev-parse", "--verify", "HEAD"],
        cwd=checkout,
        check=True,
        capture_output=True,
        text=True,
        timeout=5,
    ).stdout.strip()


class Navigation(Spans):
    """Count once per native tool call, even if several returned lines overlap."""

    def __init__(self, checkout: Path, context: Row) -> None:
        super().__init__(checkout, context)
        self.repeated = {"Read": 0, "Grep": 0}
        self.checkout_only = False

    def _unstamped(self, op: str, args: Row, data: Row) -> None:
        # Ordinary symbol and graph replies omit the index head. Only the overlap metric can
        # use them, since _record still checks every source line against Git.
        if op not in {"symbol", "edit_context", *GRAPH_OPS} or any(
            r.get(k)
            for r in (args, data)
            for k in (
                "at_commit",
                "overlay",
                "working_tree",
                "presence",
                "pull_request",
                "contexts",
            )
        ):
            raise ValueError("unknown source revision")
        self.checkout_only = True

    def _grep(self, args: Row, content: Any) -> None:
        if args.get("output_mode", "files_with_matches") in ("files_with_matches", "count"):
            return
        lines = _lines(_text(content))
        if (
            args.get("output_mode") != "content"
            or args.get("-n", True) is not True
            or args.get("multiline")
            or not 1 <= len(lines) <= 32
        ):
            raise ValueError("unmeasured grep")
        for line in lines:
            # Only an unambiguous file, line number and verbatim line can earn credit.
            match = re.fullmatch(r"([^:\n]+):([1-9]\d*):(.*)", line)
            if not match:
                raise ValueError("unverified grep line")
            n = int(match[2])
            self._record(match[1], n, n, match[3] + "\n", local=True)

    def result(self, name: str, args: Row, content: Any) -> None:
        before = self.rereads
        if name == "Grep":
            try:
                self._grep(args, content)
            except (
                ValueError,
                TypeError,
                AttributeError,
                OSError,
                subprocess.SubprocessError,
                RecursionError,
            ):
                self.missing()
        else:
            super().result(name, args, content)
        if name in self.repeated and self.rereads > before:
            self.repeated[name] += 1


def measure(stdout: str, checkout: Path, revision: str, namespace: str, repo: str) -> Row:
    """Read the original stream before the caller truncates arguments for storage."""
    context = dict(revision=revision, namespace=namespace, repo=repo)
    try:
        spans = Navigation(checkout, context)
        client = Session(spans, codex=False, include_hooks=False)
        client.consume(line.encode() for line in stdout.split("\n"))
        receipt = client.receipt(context)
    except (OSError, ValueError, subprocess.SubprocessError, MixedSessions):
        return {"verified": False}
    complete = receipt["stream_complete"]
    known = complete and not spans.unknown
    terminal = client.terminal or {}
    turns = terminal.get("num_turns")
    return {
        "verified": known,
        "checkout_only": spans.checkout_only if known else None,
        "turns": turns if complete and type(turns) is int and turns >= 0 else None,
        "calls": {k: client.calls[k] for k in spans.repeated} if complete else None,
        "overlap": spans.repeated if known else None,
        "delivered": any(e["kind"] == "delivered" for e in spans.events) if known else None,
        **{k: receipt[k] for k in _BILL},
    }


_BILL = (
    "input_tokens",
    "cache_creation_input_tokens",
    "cache_read_input_tokens",
    "output_tokens",
    "dollars",
)


def summarize_navigation(rows: list[Row]) -> Row:
    """Missing evidence suppresses the affected total, never the attempt."""
    out: Row = {}
    for arm in sorted({r["arm"] for r in rows}):
        attempts = [r for r in rows if r["arm"] == arm]
        items = [r.get("navigation", {}) for r in attempts]
        verified = [r for r in items if r.get("verified")]
        out[arm] = {
            "attempts": len(items),
            "failed": sum(bool(r.get("error")) for r in attempts),
            "verified": len(verified),
            "delivered": sum(r["delivered"] for r in verified)
            if len(verified) == len(items)
            else None,
            "overlap": {
                tool: sum(r["overlap"][tool] for r in verified) for tool in ("Read", "Grep")
            }
            if len(verified) == len(items)
            else None,
            **{
                k: sum(r[k] for r in items) if all(r.get(k) is not None for r in items) else None
                for k in ("turns", *_BILL)
            },
        }
    return out
