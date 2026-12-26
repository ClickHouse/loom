"""Reduce one benchmark client's JSONL stdout to an issue-fix receipt on stdin EOF."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import stat
import sys
from collections import Counter
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from bench.client_spans import Row, Spans
from bench.session_steps.read import context as hook_context

_CONTROLS = (
    "arm",
    "task",
    "repetition",
    "model",
    "client",
    "revision",
    "cache_policy",
    "instructions",
    "oracle",
    "version",
    "tool_prefix",
    "resolved",
    "long",
    "multi_file",
    "known_site",
    "server_dollars",
    "schema_tokens_estimate",
    "hook_tokens_estimate",
    "first_correct_seconds",
    "wall_seconds",
)
CLIENT_NAME = re.compile(r"[A-Za-z0-9_.-]{1,160}")
_POINTER = re.compile(r"- .+?:\d+(?:-\d+)?(?: .*|$)")


def _name(value: Any) -> str:
    if not isinstance(value, str) or not CLIENT_NAME.fullmatch(value):
        raise ValueError("invalid name")
    return value


def _id(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("missing identifier")
    return value


def _number(value: Any) -> int | float | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= value < math.inf:
        return value
    return None


def _cut(result: Row) -> bool:
    return bool(result.get("truncated") or result.get("isTruncated") or result.get("deferred"))


class Session:
    def __init__(self, spans: Spans, *, codex: bool, include_hooks: bool) -> None:
        self.spans = spans
        self.codex = codex
        self.include_hooks = include_hooks and not codex
        self.hooks: list[str] = []
        self.pointers = 0
        self.listed: list[str] | None = None
        self.plugins: list[str] | None = None
        self.session: str | None = None
        self.started = False
        self.turn = False
        self.invalid = False
        self.terminal: Row | None = None
        self.messages: set[str] = set()
        self.seen: set[str] = set()
        self.calls: Counter[str] = Counter()
        self.pending: dict[str, tuple[str, Row, int]] = {}
        self.pending_hooks: set[str] = set()

    def _identity(self, identity: str) -> None:
        if self.session is not None and self.session != identity:
            raise MixedSessions
        self.session = identity

    def _hook(self, event: Row) -> None:
        if event.get("hook_id"):
            self.pending_hooks.discard(_id(event["hook_id"]))
        if event.get("exit_code") != 0 or not isinstance(event.get("stdout"), str):
            self.include_hooks = False
            return
        text = hook_context(event)
        if event.get("hook_event") == "UserPromptSubmit" and text.startswith(
            ("Loom index pointers for this prompt,", "Loom code.callers returned indexed")
        ):
            self.hooks.append("pointer")
            before = self.pointers
            for line in text.splitlines()[1:]:
                if not _POINTER.fullmatch(line):
                    if line.startswith("- "):
                        self.include_hooks = False
                    break
                self.pointers += 1
            if self.pointers == before:
                self.include_hooks = False
        elif event.get("hook_name") == "pointer" and not text:
            self.hooks.append("pointer")
        else:
            self.hooks.append("other")

    def _start_call(self, key: str, name: str, args: Row) -> None:
        if key in self.seen:
            raise ValueError("duplicate call")
        self.seen.add(key)
        self.calls[name] += 1
        self.pending[key] = name, args, len(self.spans.events)

    def _finish_call(self, key: str, content: Any, failed: bool, *, cut: bool) -> None:
        name, args, start = self.pending.pop(key)
        if cut:
            # A parseable prefix still leaves delivery unknown.
            self.spans.missing()
            return
        # A parallel read can finish after an answer it was issued before.
        if (
            start != len(self.spans.events)
            and not failed
            and (
                name in ("Read", "Grep", "Bash", "command_execution")
                or any(e["kind"] == "reset" for e in self.spans.events[start:])
            )
        ):
            self.spans.missing()
        elif not failed:
            self.spans.result(name, args, content)
        elif name in ("Bash", "command_execution"):
            # A nonzero exit can still expose source or change the checkout.
            self.spans.missing()
        elif name == "file_change":
            self.spans.reset()

    def claude(self, event: Row, kind: str) -> None:
        if event.get("session_id") is not None:
            self._identity(_id(event["session_id"]))
        if kind == "system":
            subtype = event.get("subtype")
            if subtype == "init":
                if self.started or self.messages:
                    raise MixedSessions
                self.started = True
                if event.get("cwd") and Path(event["cwd"]).resolve() != self.spans.root:
                    raise ValueError("client checkout differs")
                if not isinstance(event.get("tools"), list):
                    raise ValueError("missing listing")
                self.listed = [_name(t) for t in event["tools"]]
                if "plugins" in event:
                    if not isinstance(event["plugins"], list):
                        raise ValueError("missing plugins")
                    self.plugins = [_name(p["name"]) for p in event["plugins"]]
            elif subtype == "hook_started":
                self.pending_hooks.add(_id(event["hook_id"]))
            elif subtype == "hook_response":
                self._hook(event)
            elif subtype in ("compact_boundary", "context_reset", "permission_revoked"):
                self.spans.reset()
        elif kind == "result":
            self.terminal = event
        elif kind in ("assistant", "user"):
            message = event["message"]
            if kind == "assistant":
                self.messages.add(_id(message["id"]))
            blocks = message["content"]
            if kind == "user" and isinstance(blocks, str):
                return
            if not isinstance(blocks, list):
                raise ValueError("missing content")
            for block in blocks:
                tag = _id(block["type"])
                if tag == "tool_use" and kind == "assistant":
                    self._start_call(_id(block["id"]), _name(block["name"]), block.get("input", {}))
                elif tag == "tool_result" and kind == "user":
                    self._finish_call(
                        _id(block["tool_use_id"]),
                        block.get("content"),
                        block.get("is_error", False),
                        cut=_cut(block),
                    )

    def _item(self, item: Row, complete: bool) -> None:
        tag = _id(item["type"])
        if tag == "context_compaction":
            if complete:
                self.spans.reset()
            return
        if tag in ("agent_message", "reasoning", "todo_list"):
            return
        key = _id(item["id"])
        if tag == "mcp_tool_call":
            name = f"mcp__{_name(item['server'])}__{_name(item['tool'])}"
        elif tag in ("command_execution", "file_change", "web_search", "collab_tool_call"):
            name = tag
        else:
            raise ValueError("unknown item")
        if key not in self.pending or not complete:
            self._start_call(key, name, item)
        if complete:
            if self.pending[key][0] != name:
                raise ValueError("item changed kind")
            args = item.get("arguments", {}) if tag == "mcp_tool_call" else item
            self.pending[key] = name, args, self.pending[key][2]
            result = item.get("result") or {}
            if item.get("status") not in (None, "completed", "failed"):
                raise ValueError("unknown tool status")
            failed = item.get("status") == "failed" or item.get("exit_code", 0) != 0
            if tag == "mcp_tool_call":
                failed |= bool(item.get("error") or result.get("isError"))
            self._finish_call(
                key,
                result.get("content") if tag == "mcp_tool_call" else item.get("aggregated_output"),
                failed,
                cut=_cut(item) or (tag == "mcp_tool_call" and _cut(result)),
            )

    def exec_event(self, event: Row, kind: str) -> None:
        if event.get("thread_id") is not None:
            self._identity(_id(event["thread_id"]))
        if kind == "thread.started":
            if self.started:
                raise MixedSessions
            self.started = True
        elif kind == "turn.started":
            if self.turn:
                raise MixedSessions
            self.turn = True
        elif kind in ("item.started", "item.completed"):
            self._item(event["item"], kind == "item.completed")
        elif kind in ("turn.completed", "turn.failed"):
            self.terminal = event
            self.invalid |= kind == "turn.failed"
        elif kind == "error":
            self.invalid = True

    def consume(self, stream: Iterable[bytes]) -> None:
        for line in stream:
            if not line.strip():
                continue
            try:
                event = json.loads(line)
                kind = _id(event["type"])
                if self.terminal is not None:
                    raise MixedSessions
                if (kind in ("system", "assistant", "user", "result") and self.codex) or (
                    not self.codex and kind.startswith(("thread.", "turn.", "item."))
                ):
                    raise MixedSessions
                if self.codex:
                    self.exec_event(event, kind)
                else:
                    self.claude(event, kind)
            except (ValueError, TypeError, KeyError, AttributeError, RecursionError):
                # Keep a failed or cut-off attempt, including any independently observed price.
                self.invalid = True
                self.spans.reset()

    def receipt(self, context: Row) -> Row:
        result = self.terminal or {}
        usage = result.get("usage", {})
        if not isinstance(usage, dict):
            usage = {}
            self.invalid = True

        def tokens(key: str) -> int | None:
            value = usage.get(key)
            if value is not None and (type(value) is not int or value < 0):
                self.invalid = True
                return None
            return value

        fresh = tokens("input_tokens")
        cached = tokens("cached_input_tokens" if self.codex else "cache_read_input_tokens")
        if self.codex:
            if cached is None or fresh is None:
                fresh = None
            elif cached > fresh:
                self.invalid = True
                fresh = cached = None
            else:
                fresh -= cached
        created = tokens("cache_creation_input_tokens")
        output = tokens("output_tokens")
        dollars = _number(result.get("total_cost_usd"))
        if result.get("total_cost_usd") is not None and dollars is None:
            self.invalid = True
        complete = bool(
            self.started
            and self.session
            and result
            and not self.pending
            and not self.invalid
            and (self.turn if self.codex else self.messages)
        )
        measured_hooks = self.include_hooks and complete and not self.pending_hooks
        duration = _number(result.get("duration_ms"))
        return {
            **{key: context.get(key) for key in _CONTROLS},
            "wall_seconds": duration / 1000
            if duration is not None
            else context.get("wall_seconds"),
            "listed": self.listed,
            "plugins": self.plugins,
            "stream_complete": complete,
            "tool_calls": dict(self.calls),
            "answered_requests": len(self.messages) if complete and not self.codex else None,
            "hooks": self.hooks if measured_hooks else None,
            "pointers_delivered": self.pointers if measured_hooks else None,
            "input_tokens": fresh,
            "cache_read_input_tokens": cached,
            "cache_creation_input_tokens": created,
            "output_tokens": output,
            "dollars": dollars,
            "spans": self.spans.events,
            "unknown_spans": self.spans.unknown,
            "rereads": self.spans.rereads if complete and not self.spans.unknown else None,
        }


class MixedSessions(Exception):
    """A terminal charge cannot stand for two sessions."""


def collect(
    stream: Iterable[bytes],
    context: Row,
    checkout: Path,
    *,
    codex: bool,
    include_hooks: bool = False,
) -> Row:
    session = Session(Spans(checkout, context), codex=codex, include_hooks=include_hooks)
    session.consume(stream)
    return session.receipt(context)


def _decision(row: Row, client: str) -> bool:
    if set(row) != {"client", "route", "action", "recheck", "bytes"} or row["client"] != client:
        return False
    action, route, size = row["action"], row["route"], row["bytes"]
    if not isinstance(action, str) or not isinstance(route, str):
        return False
    if type(row["recheck"]) is not bool or type(size) is not int or not 0 <= size <= 480:
        return False
    if action not in {"pointer", "skip", "unavailable", "over_budget", "visible", "no_pointer"}:
        return False
    if route not in {"none", "symbol", "search", "callers", "impact", "edit", "edit_context"}:
        return False
    if action == "visible" and (row["recheck"] or route != "symbol"):
        return False
    return (action == "pointer") == bool(size) and (route == "none") == (action == "skip")


def _prompt_plan(directory: Path, identity: str, codex: bool, turns: list[Row]) -> Row | None:
    """One private hook record per completed turn. Missing observations stay unknown."""
    if not all(turn["stream_complete"] for turn in turns):
        return None
    key = hashlib.sha1(identity.encode()).hexdigest()[:12]
    path = directory / f"loom-prompt-decisions-{key}.jsonl"
    client = "codex" if codex else "claude-code"
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_nlink != 1
                or info.st_mode & 0o077
                or (hasattr(os, "getuid") and info.st_uid != os.getuid())
            ):
                return None
            raw = file.read(33 * 1024)
        if len(raw) >= 33 * 1024 or not raw.endswith(b"\n"):
            return None
        decisions = [json.loads(line) for line in raw.splitlines()]
        if len(decisions) != len(turns) or not all(_decision(row, client) for row in decisions):
            return None
    except (OSError, TypeError, KeyError, ValueError, RecursionError):
        return None
    return {
        "actions": dict(Counter(row["action"] for row in decisions)),
        "routes": dict(Counter(row["route"] for row in decisions)),
        "automatic_lookups_suppressed": sum(row["action"] == "visible" for row in decisions),
        "read_or_recheck_prompts": sum(row["recheck"] for row in decisions),
        "pointer_bytes": sum(row["bytes"] for row in decisions),
    }


def collect_turns(
    stream: Iterable[bytes],
    context: Row,
    checkout: Path,
    *,
    codex: bool,
    include_hooks: bool = False,
    prompt_receipt_dir: Path | None = None,
) -> Row:
    """Follow resumed turns with one checkout and a repeated native session identity."""
    spans = Spans(checkout, context)
    turns: list[Row] = []
    identity = None
    session = None
    complete = True
    for line in stream:
        if not line.strip():
            continue
        if session is None:
            session = Session(spans, codex=codex, include_hooks=include_hooks)
        session.consume((line,))
        if session.terminal is None:
            continue
        if not session.session or (identity is not None and identity != session.session):
            raise MixedSessions
        identity = session.session
        turn = _turn(session, complete)
        turns.append(turn)
        complete = turn["rereads"] is not None
        spans.next_turn()
        session = None
    if session is not None:
        if not session.session or (identity is not None and session.session != identity):
            raise MixedSessions
        turns.append(_turn(session, False))
        complete = False
    if not turns:
        raise MixedSessions
    plan = {}
    if prompt_receipt_dir is not None:
        plan["prompt_plan"] = (
            _prompt_plan(prompt_receipt_dir, identity, codex, turns) if identity else None
        )
    return {
        **plan,
        **{
            k: context.get(k)
            for k in ("task", "arm", "repetition", "client", "revision", "model", "cache_policy")
        },
        "turns": turns,
        "coverage_complete": complete,
    }


def _turn(session: Session, complete: bool) -> Row:
    # Terminal usage can be cumulative on resume. Never join these as distinct bills.
    receipt = session.receipt({})
    spans = session.spans
    known = complete and receipt["rereads"] is not None
    return {
        "turn": spans.turn,
        "local_repeats": spans.local_repeats if known else None,
        "reported_dollars": receipt["dollars"],
        "prior_turn_rereads": spans.prior_turn_rereads if known else None,
        "same_turn_rereads": spans.same_turn_rereads if known else None,
        "rereads": receipt["rereads"] if known else None,
        **{
            k: receipt[k]
            for k in (
                "stream_complete",
                "listed",
                "plugins",
                "tool_calls",
                "answered_requests",
                "hooks",
                "pointers_delivered",
                "input_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
                "output_tokens",
                "spans",
                "unknown_spans",
            )
        },
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("format", choices=("stream-json", "exec-json"))
    parser.add_argument("context", type=Path)
    parser.add_argument("checkout", type=Path)
    parser.add_argument(
        "--include-hook-events",
        action="store_true",
        help="the benchmark client was run with hook events included",
    )
    parser.add_argument("--turns", action="store_true", help="inspect resumed turns of one session")
    parser.add_argument(
        "--prompt-receipt-dir",
        type=Path,
        help="private client temporary directory for one recorded session",
    )
    args = parser.parse_args()
    if args.prompt_receipt_dir is not None and not args.turns:
        parser.error("--prompt-receipt-dir needs --turns")
    context = json.loads(args.context.read_text())
    try:
        reader = collect_turns if args.turns else collect
        options: dict[str, Any] = {}
        if args.turns:
            options["prompt_receipt_dir"] = args.prompt_receipt_dir
        receipt = reader(
            sys.stdin.buffer,
            context,
            args.checkout,
            codex=args.format == "exec-json",
            include_hooks=args.include_hook_events,
            **options,
        )
    except MixedSessions:
        if args.turns:
            parser.error("expected turns of one declared session")
        parser.error("expected one benchmark session and one terminal result")
    print(json.dumps(receipt, allow_nan=False))


if __name__ == "__main__":
    main()
