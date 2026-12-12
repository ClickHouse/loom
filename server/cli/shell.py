"""Shell clients of a running server (`ingest-transcript`, `memory-search`)
and `set-host` (platform admins in the operator's `.env`).
"""

from __future__ import annotations

import argparse
import hashlib
import sys
import unicodedata
import urllib.error
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.cli._client import (
    DEFAULT_BASE_URL,
    default_base_url,
    error_line,
    jwt_claims,
    refused_for_agent,
    resolve_token,
)
from server.cli._paths import write_private
from server.cli._transcript_exports import redact_secrets, sanitize_display_title
from server.cli._transcripts import format_bytes, parse_jsonl_session

if TYPE_CHECKING:
    from datetime import datetime

    from server.cli._local_sessions import LocalSession, SessionFile
    from server.cli._transcript_exports import ExportTurn


def _cmd_memory_search(args: argparse.Namespace) -> int:
    """Run memory.search from the shell.

    Default: human-readable list. With --json-agent: a self-describing
    {"command": "search", "query": ..., "results": [...]} envelope for
    line-oriented-JSON pipelines.
    """
    import asyncio
    import json as _json
    import sys

    import httpx

    token, source = resolve_token(args.token)
    if refused_for_agent(source):
        return 2
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    # The token's org: authz checks the body's org against it.
    org = args.org or str(jwt_claims(token).get("org") or "") or "dev"
    body = {
        "org": org,
        "namespace": args.namespace,
        "agent": args.agent,
        "user_id": args.user_id,
        "query": args.query,
        "top_k": int(args.top_k),
        "search_mode": args.search_mode,
    }
    if args.namespace_scope:
        body["namespace_scope"] = args.namespace_scope
    if args.reviewed_only:
        # A namespace's default body tier may be one the filter refuses; the command
        # prints memory rows.
        body |= {"reviewed_only": True, "bodies": "full"}

    async def _go() -> int:
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                r = await client.post(
                    f"{args.server_url}/v1/memory.search",
                    json=body,
                    headers=headers,
                )
            except httpx.HTTPError as e:  # refused, timed out, dropped
                print(
                    f"  ✗ memory.search: no answer from {args.server_url} ({type(e).__name__})",
                    file=sys.stderr,
                )
                return 1
            if r.status_code != 200:
                line = error_line(r.status_code, r.reason_phrase, r.content)
                print(f"  ✗ memory.search returned {line}", file=sys.stderr)
                return 1
            try:
                data = r.json()
            except ValueError:
                data = None
            if not isinstance(data, dict):
                print(
                    f"  ✗ memory.search: {args.server_url} did not answer a JSON object",
                    file=sys.stderr,
                )
                return 1
            if _filter_not_applied(args, data):
                return 1
            results = [h for h in data.get("results") or [] if isinstance(h, dict)]
            taken_up = [h for h in data.get("taken_up_results") or [] if isinstance(h, dict)]
            if args.json_agent:
                envelope = {
                    "command": "search",
                    "query": args.query,
                    "namespace": args.namespace,
                    "results": [_agent_hit(h) for h in results],
                    "taken_up_results": [
                        {**_agent_hit(h), "author": h.get("author", "")} for h in taken_up
                    ],
                }
                print(_json.dumps(envelope, indent=2))
                return 0
            if not results and not taken_up:
                print("  (no hits)")
                return 0
            _print_home(results, args)
            _print_taken_up(taken_up)
            return 0

    return asyncio.run(_go())


def _filter_not_applied(args: argparse.Namespace, data: dict[str, Any]) -> bool:
    """Whether the server ignored `--reviewed-only`, and so answered unfiltered hits:
    says so on stderr, and in the `--json-agent` envelope, so that none is printed."""
    import json
    import sys

    if not args.reviewed_only or "reviewed_only" not in (data.get("ignored_args") or []):
        return False
    error = "this server did not apply --reviewed-only"
    if args.json_agent:
        envelope = {
            "command": "search",
            "query": args.query,
            "namespace": args.namespace,
            "results": [],
            "taken_up_results": [],
            "error": error,
        }
        print(json.dumps(envelope, indent=2))
    print(error, file=sys.stderr)
    return True


def _print_home(results: list[dict[str, Any]], args: argparse.Namespace) -> None:
    """The hits of the addressed namespace, numbered, each with its excerpt. Under a
    definition whose guidance carries a dispute object, one item per other claim: data
    with its own writer, under a lead that prefers no claim, its body on one line. A
    claim that is itself a hit is printed once: its excerpt starts with the lead. A
    disputed definition whose dispute object is incomplete says so: once for the
    definitions that share a key with it, after the last of them printed, and after the
    read that lists every claim when no line named it yet."""
    from server.memory.domain.context_layout import (
        dispute_item_line,
        place_dispute_items,
        unshown_note,
        unshown_notes,
    )

    if results:
        print(f"  {len(results)} hit(s) for {args.query!r}:")
    else:
        print(f"  (no hits in {_one_line(args.namespace)})")
    disputes = [
        (
            str(h.get("memory_key") or "")
            if (h.get("namespace") or args.namespace) == args.namespace
            else "",
            (h.get("use_guidance") or {}).get("definition_dispute"),
        )
        for h in results
    ]
    leads, under = place_dispute_items(disputes)
    read_named = False
    rows = zip(results, leads, under, unshown_notes(disputes), strict=True)
    for i, (h, lead, claims, noted) in enumerate(rows, 1):
        src = h.get("source", "fact")
        src_tag = "" if src == "fact" else f"[{src}] "
        key = h.get("memory_key", "")
        excerpt = (h.get("content_excerpt") or "").replace("\n", " ")[:160]
        sim = h.get("similarity", 0.0)
        print(f"  {i:2d}. {src_tag}{key}  (sim={sim:.3f})")
        lines = [f"{lead + ' ' if lead else ''}{excerpt}"]
        for claim in claims:
            lines.append(_one_line(dispute_item_line(claim, body_chars=160, read=not read_named)))
            read_named = True
        if noted:
            lines[-1] += unshown_note(read=not read_named)
            read_named = True
        for line in lines:
            print(f"      {line}")


def _agent_hit(h: dict[str, Any]) -> dict[str, Any]:
    """One hit of the `--json-agent` envelope, with its use guidance as served."""
    hit = {
        "memory_key": h.get("memory_key"),
        "content": h.get("content_excerpt"),
        "similarity": h.get("similarity"),
        "source": h.get("source", "fact"),
        "temporal_anchor": h.get("temporal_anchor", ""),
        "namespace": h.get("namespace", ""),
    }
    if h.get("use_guidance") is not None:
        hit["use_guidance"] = h["use_guidance"]
    return hit


def _one_line(text: object) -> str:
    """`text` on one terminal line: each control character becomes a space, so a stored
    value cannot start a line of its own or move the cursor."""
    return "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(text or ""))


def _print_taken_up(hits: list[dict[str, Any]]) -> None:
    """The taken-up hits of a search, in the order answered, each namespace's under one
    heading line."""
    groups: dict[str, list[dict[str, Any]]] = {}
    for h in hits:
        groups.setdefault(str(h.get("namespace") or ""), []).append(h)
    for namespace, group in groups.items():
        print(f"  From {_one_line(namespace)} (taken up):")
        for i, h in enumerate(group, 1):
            author = _one_line(h.get("author"))
            by = f"  by {author}" if author else ""
            sim = float(h.get("similarity") or 0.0)
            print(f"  {i:2d}. {_one_line(h.get('memory_key'))}  (sim={sim:.3f}){by}")
            print(f"      {_one_line(h.get('content_excerpt'))[:160]}")


def _default_thread_id(src: Path) -> str:
    """The thread a transcript file lands in: its resolved path, so editing or
    re-exporting the file appends to the same thread instead of starting one."""
    return f"ingest-{hashlib.sha256(str(src).encode()).hexdigest()[:16]}"


def _turn_msg_ids(turns: list[dict[str, str]]) -> list[str]:
    """One msg_id per turn from its role and content, plus how many identical
    turns came before it. conversation.append skips a (thread, msg_id) that
    already landed, so a re-ingest writes only the turns that are new, and a
    turn inserted mid-file does not shift the ids of the turns after it."""
    seen: dict[tuple[str, str], int] = {}
    out: list[str] = []
    for t in turns:
        pair = (t["role"], t["content"])
        n = seen.get(pair, 0)
        seen[pair] = n + 1
        out.append(hashlib.sha256(f"{pair[0]}\n{n}\n{pair[1]}".encode()).hexdigest()[:32])
    return out


def _http_error_line(e: urllib.error.HTTPError) -> str:
    """`error_line` of an urllib HTTPError."""
    try:
        raw = e.read() or b""
    except OSError:
        raw = b""
    return error_line(e.code, str(e.reason), raw)


def _check_export_append_support(base: str, headers: dict[str, str]) -> int:
    """Verify via `ops.capabilities` that the server supports `conversation.import`."""
    import json as _json
    import urllib.request

    req = urllib.request.Request(
        f"{base}/v1/ops.capabilities",
        data=b"{}",
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_resp = resp.read()
    except urllib.error.HTTPError as e:
        print(f"ERROR: could not check server capabilities: {_http_error_line(e)}", file=sys.stderr)
        return 6
    except urllib.error.URLError as e:
        print(f"ERROR: network error checking server capabilities: {e}", file=sys.stderr)
        return 7
    except OSError as e:
        print(
            f"ERROR: no answer from {base} ({type(e).__name__}: {e})",
            file=sys.stderr,
        )
        return 1
    try:
        parsed = _json.loads(raw_resp or b"{}")
    except _json.JSONDecodeError:
        parsed = {}
    ops = parsed.get("ops") if isinstance(parsed, dict) else None
    append_op = next(
        (
            op
            for op in (ops if isinstance(ops, list) else [])
            if isinstance(op, dict) and op.get("name") == "conversation.import"
        ),
        None,
    )
    if append_op is None:
        print(
            f"ERROR: server at {base} does not support conversation.import; "
            "upgrade the server before importing exports",
            file=sys.stderr,
        )
        return 4
    return 0


def _recording_off(namespace: str, written: int) -> int:
    """Say the namespace records no transcripts and stop there, successfully."""
    print(f"recording is disabled on {namespace}; stopped after {written} turn(s)")
    return 0


def _post_conversation_turn(
    base: str,
    headers: dict[str, str],
    body: dict[str, Any],
    index: int,
    written: int,
    *,
    use_import_op: bool = False,
) -> tuple[int, dict[str, Any]]:
    """POST one `conversation.append` or `conversation.import` payload."""
    import json as _json
    import urllib.request

    data = _json.dumps(body).encode("utf-8")
    req = (
        urllib.request.Request(
            f"{base}/v1/conversation.import", data=data, headers=headers, method="POST"
        )
        if use_import_op
        else urllib.request.Request(
            f"{base}/v1/conversation.append", data=data, headers=headers, method="POST"
        )
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw_resp = resp.read()
    except urllib.error.HTTPError as e:
        print(f"ERROR: turn {index} failed: {_http_error_line(e)}", file=sys.stderr)
        return 6, {}
    except urllib.error.URLError as e:
        print(f"ERROR: turn {index} network error: {e}", file=sys.stderr)
        return 7, {}
    except OSError as e:  # a read timeout or a dropped connection after connect
        print(
            f"ERROR: turn {index}: no answer from {base} ({type(e).__name__}: {e}); "
            f"{written} turn(s) were written before it",
            file=sys.stderr,
        )
        return 1, {}
    if not raw_resp:
        return 0, {}
    try:
        parsed = _json.loads(raw_resp)
    except _json.JSONDecodeError:
        return 0, {}
    return 0, parsed if isinstance(parsed, dict) else {}


def _select_export_conversations(
    args: argparse.Namespace, fmt: str, convs: list[Any]
) -> list[Any] | None:
    """Filter and pick conversations from an export; return None if user quit or errored."""
    from server.cli._transcript_exports import (
        filter_conversations,
        format_conversation_table,
        parse_date_bound,
        parse_selection,
    )

    try:
        since_raw = str(getattr(args, "since", "") or "")
        until_raw = str(getattr(args, "until", "") or "")
        since = parse_date_bound(since_raw) if since_raw else None
        until = parse_date_bound(until_raw, end_of_day=True) if until_raw else None
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return None

    filtered = filter_conversations(
        convs,
        title=str(getattr(args, "title", "") or ""),
        since=since,
        until=until,
    )
    if getattr(args, "list", False):
        print(format_conversation_table(fmt, filtered))
        return []
    if not filtered:
        print(f"Detected {fmt} export: 0 matching conversation(s).")
        return []

    select_spec = str(getattr(args, "select", "") or "").strip()
    if select_spec:
        try:
            return parse_selection(select_spec, filtered)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return None

    if sys.stdin.isatty() and not getattr(args, "dry_run", False):
        print(format_conversation_table(fmt, filtered))
        try:
            reply = input("Select conversations to import (e.g. 1,3-5, all, or q to quit): ")
        except EOFError:
            return []
        try:
            return parse_selection(reply, filtered)
        except ValueError as e:
            print(f"ERROR: {e}", file=sys.stderr)
            return None

    if not getattr(args, "dry_run", False) and not any(
        str(getattr(args, name, "") or "").strip() for name in ("title", "since", "until")
    ):
        print(
            "ERROR: non-interactive imports require --select (use --select all for everything) "
            "or a title/date filter.",
            file=sys.stderr,
        )
        return None
    return filtered


def _ingest_export_zip(args: argparse.Namespace, src: Path, token: str) -> int:
    """Read a Claude or ChatGPT `.zip` export, select conversations, redact, and append."""
    from server.cli._transcript_exports import (
        read_export_zip,
        sanitize_display_title,
    )

    try:
        fmt, convs = read_export_zip(src)
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 4

    picked = _select_export_conversations(args, fmt, convs)
    if picked is None:
        return 4
    if not picked:
        return 0
    if args.thread_id and len(picked) > 1:
        print(
            "ERROR: --thread-id can only be used when importing a single conversation",
            file=sys.stderr,
        )
        return 4

    if args.dry_run:
        total_turns = sum(len(c.turns) for c in picked)
        print(f"would ingest {total_turns} turns across {len(picked)} {fmt} conversation(s)")
        for c in picked:
            tid = sanitize_display_title(args.thread_id or c.conv_id)
            print(f"  {tid} ({len(c.turns)} turns): {sanitize_display_title(c.title)}")
        return 0

    base = args.server_url.rstrip("/")
    namespace = args.namespace
    org = args.org or str(jwt_claims(token).get("org") or "") or "dev"
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}

    cap_code = _check_export_append_support(base, headers)
    if cap_code != 0:
        return cap_code

    tally = _ImportTally()
    identity = {"org": org, "namespace": namespace, "agent": args.agent}
    for c in picked:
        code = _import_turns(
            c.turns,
            base=base,
            headers=headers,
            identity=identity,
            thread_id=args.thread_id or c.conv_id,
            token=token,
            tally=tally,
        )
        if code != 0:
            return code
        if tally.logging_disabled:
            return _recording_off(namespace, tally.written)

    print(
        f"✓ ingested {tally.written} turns across {len(picked)} {fmt} conversation(s) "
        f"on {namespace} ({tally.skipped} skipped)"
    )
    return 0


@dataclass
class _ImportTally:
    """What `_import_turns` did across the threads of one command."""

    written: int = 0
    # Turns not written: duplicates of stored ones, or past retention.
    skipped: int = 0
    duplicates: int = 0
    logging_disabled: bool = False
    # Turns the server refused to store (past retention or deleted), by msg_id.
    refused: set[str] = field(default_factory=set)


def _import_turns(
    turns: Iterable[ExportTurn],
    *,
    base: str,
    headers: dict[str, str],
    identity: dict[str, str],
    thread_id: str,
    token: str,
    tally: _ImportTally,
    metadata: dict[str, Any] | None = None,
    clip: bool = True,
) -> int:
    """POST each turn to `conversation.import` with its own `ts`, redacted first,
    and cut to `transcript_export_max_content_chars` when `clip` (an export's turn).

    Returns 0, or the exit code of the first failure. Stops early with
    `tally.logging_disabled` set when the namespace records no transcripts.
    """
    import time

    from server.cli._transcript_exports import redact_head

    for turn in turns:
        idx = tally.written + tally.skipped
        body: dict[str, Any] = {
            **identity,
            "thread_id": thread_id,
            "msg_id": turn.msg_id,
            "role": turn.role,
            "content": (
                redact_head(turn.content, token=token)
                if clip
                else redact_secrets(turn.content, token=token)
            ),
            "source_class": "imported",
        }
        if metadata:
            body["metadata"] = metadata
        if turn.ts is not None:
            body["ts"] = turn.ts.isoformat()
        code, resp = _post_conversation_turn(
            base, headers, body, idx, tally.written, use_import_op=True
        )
        if code != 0:
            return code
        ignored = {str(x) for x in (resp.get("ignored_args") or [])}
        if ignored & {"ts", "source_class"}:
            print(
                "ERROR: server ignored ts/source_class on conversation.import; aborting import",
                file=sys.stderr,
            )
            return 4
        reason = str(resp.get("reason") or "")
        if resp.get("stored") is False:
            if reason == "logging_disabled":
                tally.logging_disabled = True
                return 0
            tally.skipped += 1
            tally.refused.add(turn.msg_id)
        elif reason == "duplicate":
            tally.skipped += 1
            tally.duplicates += 1
        else:
            tally.written += 1
        if idx % 30 == 29:
            time.sleep(0.5)
    return 0


def _confirm_local_import(files: list[SessionFile], extract_count: int, yes: bool) -> int:
    """Name the projects and the sessions that may reach the model, then confirm.

    Returns 0 to go on, -1 when the user declines, or an exit code.
    """
    from server.cli._transcript_exports import sanitize_display_title

    projects = sorted({(f.source, f.project) for f in files})
    print(f"{len(files)} session(s) from {len(projects)} project(s):")
    for source, project in projects:
        print(f"  {source:<11}  {sanitize_display_title(project)}")
    print(
        f"Up to {extract_count} memory extraction call(s) (each calls the model); "
        "a session already captured or already extracted is skipped."
    )
    if yes:
        return 0
    if not sys.stdin.isatty():
        print("ERROR: non-interactive local session import requires --yes.", file=sys.stderr)
        return 4
    try:
        reply = input("Continue? [y/N] ").strip().lower()
    except EOFError:
        reply = ""
    return 0 if reply in ("y", "yes") else -1


@dataclass
class _LocalRun:
    """One `--project` import: where it writes and what it did so far."""

    base: str
    headers: dict[str, str]
    identity: dict[str, str]
    token: str
    tally: _ImportTally = field(default_factory=_ImportTally)
    sessions_written: int = 0
    captured: int = 0
    extracted: int = 0


def _post_op(
    run: _LocalRun, op: str, body: dict[str, Any], what: str
) -> tuple[int, dict[str, Any]]:
    """`post_op` with its status turned into an exit code: `(0, response)`, or
    6 for an error answer and 7 for no answer, after printing why."""
    from server.cli._client import post_op

    status, out = post_op(run.base, op, body, run.token, timeout=15)
    if 200 <= status < 300:
        return 0, out
    detail = out.get("detail")
    print(f"ERROR: {what} failed: {status or 'no answer'} {detail}", file=sys.stderr)
    return (6 if status else 7), {}


# The metadata key on the newest turn of an extraction window that no agent had
# stored, naming the window's last turn: the newest one is where the next run
# resumes.
_WINDOW_END = "import_window_end"


@dataclass
class _ThreadState:
    """What `conversation.get` says about one session's thread."""

    held: set[str]  # msg_ids another agent stored
    peer_count: int  # how many turns another agent stored
    marked: str  # the window end this importer marked last, or ''
    own: set[str]  # msg_ids this importer stored
    # Turns before this are refused by `conversation.import`; None: no retention.
    retention_cutoff: datetime | None
    # msg_ids this importer stored that were deleted since: `conversation.import`
    # refuses them, so they are neither written nor extracted again. Read once the
    # session is known to be this importer's to import.
    deleted: set[str] = field(default_factory=set)


def _read_thread(
    run: _LocalRun, thread_id: str, agent: str
) -> tuple[int, list[dict[str, Any]], dict[str, Any]]:
    """Every stored turn of `thread_id` under `agent` ("*" for all), newest first,
    and the first page's answer."""
    out: list[dict[str, Any]] = []
    first: dict[str, Any] = {}
    page = 1000
    while True:
        code, resp = _post_op(
            run,
            "conversation.get",
            {
                **run.identity,
                "agent": agent,
                "thread_id": thread_id,
                "include_messages": True,
                "order": "desc",
                "limit": page,
                "offset": len(out),
            },
            f"reading thread {thread_id}",
        )
        if code != 0:
            return code, [], {}
        first = first or resp
        raw = resp.get("messages")
        got = [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
        out.extend(got)
        if len(got) < page:
            return 0, out, first


def _deleted_turns(run: _LocalRun, thread_id: str, msg_ids: Sequence[str]) -> tuple[int, set[str]]:
    """Which of `msg_ids` this importer stored and the thread's owner deleted since:
    the server answers for the ids it is asked about, so a long thread's deleted turns
    are all found."""
    out: set[str] = set()
    step = 1000  # conversation.get's msg_ids limit
    for i in range(0, len(msg_ids), step):
        code, resp = _post_op(
            run,
            "conversation.get",
            {
                **run.identity,
                "thread_id": thread_id,
                "msg_ids": list(msg_ids[i : i + step]),
            },
            f"checking the deleted turns of {thread_id}",
        )
        if code != 0:
            return code, set()
        out.update(str(m) for m in resp.get("deleted_msg_ids") or [])
    return 0, out


def _thread_state(run: _LocalRun, thread_id: str) -> tuple[int, _ThreadState | None]:
    from server.cli._transcript_exports import parse_iso_ts

    code, every, answer = _read_thread(run, thread_id, "*")
    if code != 0:
        return code, None
    if "retention_cutoff" not in answer:
        print(
            "ERROR: the server does not report its conversation retention; "
            "upgrade it to import local sessions.",
            file=sys.stderr,
        )
        return 4, None
    if answer.get("imported_extraction") is not True:
        print(
            "ERROR: the server does not extract imported turns as imported; an operator "
            "turns on memory_extract_declared_source_class once every replica runs a build "
            "that has it.",
            file=sys.stderr,
        )
        return 4, None
    me = run.identity["agent"]
    peer = [m for m in every if str(m.get("agent") or "") not in ("", me)]
    code, own, _ = _read_thread(run, thread_id, me)
    if code != 0:
        return code, None
    marked = next(
        (
            str(m["metadata"][_WINDOW_END])
            for m in own
            if isinstance(m.get("metadata"), dict)
            and isinstance(m["metadata"].get(_WINDOW_END), str)
        ),
        "",
    )
    return 0, _ThreadState(
        held={str(m.get("msg_id") or "") for m in peer},
        peer_count=len(peer),
        marked=marked,
        own={str(m.get("msg_id") or "") for m in own},
        retention_cutoff=parse_iso_ts(answer.get("retention_cutoff")),
    )


def _extracted_by_others(
    run: _LocalRun, session_id: str, turns: Sequence[ExportTurn]
) -> tuple[int, set[str]]:
    """The msg_ids of `turns` another agent, such as the plugin, sent to an
    extraction of `session_id` that has not failed. A batch holds the newest
    `message_count` user and assistant turns at or before it was queued: the plugin
    keeps a batch's newest turns when it trims one to fit. The queue keeps a batch
    for 30 days."""
    from server.cli._transcript_exports import parse_iso_ts

    code, resp = _post_op(
        run,
        "memory.extraction_status",
        {
            "org": run.identity["org"],
            "namespace": run.identity["namespace"],
            "agent": "*",
            "session_id": session_id,
            "limit": 500,
        },
        f"reading extraction status of {session_id}",
    )
    raw = resp.get("batches")
    batches: list[Any] = raw if isinstance(raw, list) else []
    said = [t for t in turns if t.role in ("user", "assistant") and t.ts is not None]
    covered: set[str] = set()
    for b in batches:
        if not isinstance(b, dict) or b.get("status") == "failed":
            continue
        if b.get("agent") == run.identity["agent"]:
            continue
        at = parse_iso_ts(b.get("enqueued_at"))
        count = b.get("message_count")
        if at is None or not isinstance(count, int) or count <= 0:
            continue
        before = [t for t in said if t.ts is not None and t.ts <= at]
        covered.update(t.msg_id for t in before[-count:])
    return code, covered


# A turn this close to the retention cutoff counts as past it, so the cutoff
# moving during a run cannot refuse a window's mark after the window was queued.
_RETENTION_MARGIN = timedelta(hours=1)


def _session_to_import(
    run: _LocalRun, file: SessionFile
) -> tuple[int, LocalSession | None, _ThreadState | None]:
    """The session and what its thread holds, or None for a session with nothing to
    import: no turns, or one another agent logged, which is left to it."""
    from server.cli._local_sessions import load_session

    sess = load_session(file)
    if sess is None:
        return 0, None, None
    ids = [t.msg_id for t in sess.turns]
    code, state = _thread_state(run, file.session_id)
    if code != 0 or state is None:
        return code, None, None
    if state.peer_count and (not state.held & set(ids) or set(ids) <= state.held):
        run.captured += 1
        return 0, None, None
    code, state.deleted = _deleted_turns(run, file.session_id, ids)
    if code != 0:
        return code, None, None
    return 0, sess, state


def _pending_turns(turns: Sequence[ExportTurn], marked: str) -> list[ExportTurn]:
    """The turns after the window end this importer marked last. A prompt still waiting
    for its reply is left out: it waits, unwritten, to be extracted with it."""
    ids = [t.msg_id for t in turns]
    pending = list(turns[ids.index(marked) + 1 :] if marked in ids else turns)
    replied = max((i for i, t in enumerate(pending) if t.role == "assistant"), default=-1)
    if any(t.role == "user" for t in pending[replied + 1 :]):
        pending = pending[: replied + 1]
    return pending


def _store_head(
    run: _LocalRun,
    thread_id: str,
    state: _ThreadState,
    write: Callable[[Sequence[ExportTurn]], int],
    head: Sequence[ExportTurn],
    extractable: Sequence[ExportTurn],
) -> int:
    """Store a window's turns but its closing one, then learn which of the turns to
    extract were deleted meanwhile (one more `conversation.get` per window): the
    closing turn is not written until the window is queued, so a turn deleted in
    between would otherwise be extracted."""
    code = write(head)
    state.own.update(t.msg_id for t in head)  # a carried window does not send them again
    if code != 0 or run.tally.logging_disabled:
        return code
    code, gone = _deleted_turns(run, thread_id, [t.msg_id for t in extractable])
    state.deleted |= gone
    return code


def _ingest_one_local_session(run: _LocalRun, file: SessionFile) -> int:
    """Import one session's turns and queue each extraction window at least once.

    Turns another agent stored (the plugin logs a session by the transcript's
    uuids) are not written again; when it stored turns under none of the local
    ids, it logged the session its own way and the session is left to it. The
    turns go in windows the size the plugins send. Once a window is queued, the
    newest of its turns no agent stored yet is written carrying the mark naming
    the window's end, so a rerun resumes after the newest mark: a window whose
    queueing failed is queued again, a finished session queues nothing, and turns
    the session gained later go in new windows. A turn is written only in the run
    that can mark its window: a closing prompt with no reply yet, and a closing
    window too little to extract, wait unwritten to be joined to later turns.

    Turns past the retention cutoff `conversation.get` reports are neither written
    nor extracted; a window with no other turn to write is left out whole, so no
    run queues it. A window is queued again, and its memories deduplicate, when the
    write of its mark failed or the turn holding the mark was deleted.
    """
    from server.cli._local_sessions import can_carry, extraction_windows, window_messages
    from server.cli._transcript_exports import redact_head

    code, sess, state = _session_to_import(run, file)
    if sess is None or state is None:
        return code
    thread_id = file.session_id
    pending = _pending_turns(sess.turns, state.marked)
    if not pending:
        return 0
    code, covered = _extracted_by_others(run, thread_id, sess.turns)
    if code != 0:
        return code
    redact = partial(redact_head, token=run.token)

    def left_out(t: ExportTurn) -> bool:
        # The server's cutoff bounds age; a deleted turn, and any other refusal,
        # leaves out that turn alone.
        if t.msg_id in state.deleted or t.msg_id in run.tally.refused:
            return True
        cutoff = state.retention_cutoff
        return cutoff is not None and t.ts is not None and t.ts < cutoff + _RETENTION_MARGIN

    def write(turns: Sequence[ExportTurn], metadata: dict[str, Any] | None = None) -> int:
        return _import_turns(
            turns,
            base=run.base,
            headers=run.headers,
            identity=run.identity,
            thread_id=thread_id,
            token=run.token,
            tally=run.tally,
            metadata=metadata,
            clip=False,
        )

    def mine(window: Sequence[ExportTurn]) -> list[ExportTurn]:
        # Turns another agent's batch sent are not extracted here.
        return [t for t in window if not left_out(t) and t.msg_id not in covered]

    written_before = run.tally.written
    windows = extraction_windows(pending, redact)
    carry: list[ExportTurn] = []  # a window too little to extract, joined to the next
    for n, window in enumerate(windows, 1):
        window = [*carry, *window]
        carry = []
        fresh = [
            t
            for t in window
            if t.msg_id not in state.held and t.msg_id not in state.own and not left_out(t)
        ]
        if not fresh:
            continue  # stored already, deleted, or past retention
        if mine(window) and not window_messages(mine(window), redact):
            if n == len(windows):
                break  # too little yet: it waits, unwritten, for the turns that follow
            if can_carry(mine(window)):
                carry = window
                continue
        *head, last = fresh
        code = _store_head(run, thread_id, state, write, head, mine(window))
        if code != 0 or run.tally.logging_disabled:
            return code
        msgs = window_messages(mine(window), redact)  # after the write: it may refuse turns
        if msgs:
            code = _queue_window(run, file, msgs)
            if code != 0:
                return code  # the window's mark stays unwritten: a rerun queues it
        elif mine(window):
            # The server refused turns of it: too little is left, so it is not marked.
            if n == len(windows):
                code = write([last])  # stored, unmarked: it waits for the turns that follow
                if code != 0:
                    return code
                break
            if can_carry(mine(window)):
                carry = window
                continue
        code = write([last], {_WINDOW_END: window[-1].msg_id})
        if code != 0 or run.tally.logging_disabled:
            return code
    if run.tally.written > written_before:
        run.sessions_written += 1
    return 0


def _queue_window(run: _LocalRun, file: SessionFile, msgs: list[dict[str, str]]) -> int:
    code, _ = _post_op(
        run,
        "memory.set_from_messages",
        {
            **run.identity,
            "session_id": file.session_id,
            "messages": msgs,
            "extra_tags": [
                f"source:{file.source}",
                "import:local-session",
                f"project:{file.project_name}",
            ],
            "observation_date": file.ended_at.strftime("%Y-%m-%d") if file.ended_at else "",
            # Facts from a backfilled transcript carry the imported class.
            "source_class": "imported",
            "defer": True,
        },
        f"queueing extraction of {file.session_id}",
    )
    if code == 0:
        run.extracted += 1
    return code


def _ingest_local_sessions(args: argparse.Namespace, token: str) -> int:
    """Import the local Claude Code / Codex sessions of the `--project` projects."""
    from server.cli._local_sessions import (
        extraction_windows,
        filter_sessions,
        find_local_sessions,
        load_session,
        window_messages,
    )
    from server.cli._transcript_exports import redact_head, sanitize_display_title

    projects = [str(p) for p in args.project]
    if any(not p.strip() for p in projects):
        print("ERROR: --project must not be empty.", file=sys.stderr)
        return 4
    if str(args.agent).strip() in ("", "*", "-"):
        # `-` and `*` read every agent's turns, so the import could not tell its own
        # turns from another agent's.
        print("ERROR: --agent must name one agent, not '-' or '*'.", file=sys.stderr)
        return 4
    if args.thread_id:
        # A session is imported under its own id, the thread the plugins log it on,
        # so the already-captured and already-extracted checks can find it.
        print("ERROR: --thread-id cannot be used with --project.", file=sys.stderr)
        return 4
    if args.newest < 0:
        print("ERROR: --newest must be >= 0.", file=sys.stderr)
        return 4
    if args.list or any(
        str(getattr(args, n) or "").strip() for n in ("title", "since", "until", "select")
    ):
        print(
            "ERROR: --list, --title, --since, --until and --select require a .zip export.",
            file=sys.stderr,
        )
        return 4
    selected, active = filter_sessions(find_local_sessions(), projects=projects, newest=args.newest)
    if active:
        print(
            f"skipping {active} session(s) written in the last few minutes (may still be running)"
        )
    if not selected:
        print("No matching local Claude Code or Codex sessions found; see --discover.")
        return 0

    # One session's turns in memory at a time.
    turn_counts: dict[Path, int] = {}
    extract_count = 0

    def redact(text: str, n: int) -> str:
        return redact_head(text, n, token=token or None)

    for f in selected:
        sess = load_session(f)
        turn_counts[f.path] = len(sess.turns) if sess else 0
        if sess is not None:
            extract_count += sum(
                1 for w in extraction_windows(sess.turns, redact) if window_messages(w, redact)
            )
    if args.dry_run:
        print(
            f"would ingest {sum(turn_counts.values())} turns across {len(selected)} session(s) "
            f"(up to {extract_count} extraction call(s))"
        )
        for f in selected:
            print(
                f"  {sanitize_display_title(f.session_id)} ({f.source}, "
                f"{turn_counts[f.path]} turns): {sanitize_display_title(f.project)}"
            )
        return 0

    confirm = _confirm_local_import(selected, extract_count, args.yes)
    if confirm == -1:
        print("cancelled; nothing was sent")
        return 0
    if confirm != 0:
        return confirm

    base = args.server_url.rstrip("/")
    headers = {"Content-Type": "application/json", "Authorization": f"Bearer {token}"}
    cap_code = _check_export_append_support(base, headers)
    if cap_code != 0:
        return cap_code
    run = _LocalRun(
        base=base,
        headers=headers,
        identity={
            "org": args.org or str(jwt_claims(token).get("org") or "") or "dev",
            "namespace": args.namespace,
            "agent": args.agent,
        },
        token=token,
    )
    for f in selected:
        code = _ingest_one_local_session(run, f)
        if code != 0:
            return code
        if run.tally.logging_disabled:
            return _recording_off(args.namespace, run.tally.written)

    print(
        f"✓ ingested {run.tally.written} turns from {run.sessions_written} session(s) "
        f"on {args.namespace} ({len(selected)} scanned, {run.tally.skipped} turns skipped, "
        f"{run.captured} already captured by another agent, "
        f"{run.extracted} queued for extraction)"
    )
    return 0


def _discover_local_projects(args: argparse.Namespace) -> int:
    """`--discover`: list the local Claude Code and Codex projects, writing nothing."""
    if getattr(args, "file", None) or getattr(args, "project", None):
        print(
            "ERROR: --discover cannot be combined with --file or --project.",
            file=sys.stderr,
        )
        return 4
    from server.cli._local_sessions import discover_projects

    summaries = discover_projects()
    if not summaries:
        print("No Claude Code or Codex sessions found.")
        return 0
    for s in summaries:
        srcs = ", ".join(s.sources)
        span = (
            s.earliest_date
            if s.earliest_date == s.latest_date
            else f"{s.earliest_date}..{s.latest_date}"
        )
        print(
            f"{sanitize_display_title(s.project)}  [{srcs}]  {s.session_count} session(s)  "
            f"{span}  {format_bytes(s.total_bytes)}"
        )
    print("Import a project's sessions with --project <path>.")
    return 0


def _import_session_file(
    args: argparse.Namespace,
    base: str,
    headers: dict[str, str],
    org: str,
    thread_id: str,
    turns: list[dict[str, str]],
    msg_ids: list[str],
) -> int:
    """A Claude Code or Codex `.jsonl` through `conversation.import`: each turn keeps
    its own time and the `imported` class, and a turn already stored counts as skipped."""
    from server.cli._transcript_exports import (
        ExportTurn,
        normalize_turn_timestamps,
        parse_iso_ts,
    )

    stamped = normalize_turn_timestamps(
        [
            ExportTurn(
                role=t["role"],
                content=t["content"],
                msg_id=msg_ids[i],
                ts=parse_iso_ts(t.get("timestamp") or None),
            )
            for i, t in enumerate(turns)
        ],
        None,
    )
    cap_code = _check_export_append_support(base, headers)
    if cap_code != 0:
        return cap_code
    tally = _ImportTally()
    code = _import_turns(
        stamped,
        base=base,
        headers=headers,
        identity={"org": org, "namespace": args.namespace, "agent": args.agent},
        thread_id=thread_id,
        token=headers["Authorization"].removeprefix("Bearer "),
        tally=tally,
        clip=False,
    )
    if code != 0:
        return code
    if tally.logging_disabled:
        return _recording_off(args.namespace, tally.written)
    print(
        f"✓ ingested {tally.written} turns into thread {thread_id} on {args.namespace} "
        f"({tally.skipped} skipped)"
    )
    return 0


def _append_turns(
    args: argparse.Namespace,
    base: str,
    headers: dict[str, str],
    org: str,
    thread_id: str,
    turns: list[dict[str, str]],
    msg_ids: list[str],
) -> int:
    """Append a markdown or JSON file's turns, one `conversation.append` each.

    A turn the server already holds, or removed meanwhile, is not counted as new."""
    import time

    namespace = args.namespace
    # No conversation.create — append works against an unknown thread_id;
    # the thread row is implicit. One append per turn, fail-fast.
    written = 0
    skipped = 0
    for i, turn in enumerate(turns):
        body = {
            "org": org,
            "namespace": namespace,
            "agent": args.agent,
            "thread_id": thread_id,
            "msg_id": msg_ids[i],
            "role": turn["role"],
            "content": turn["content"],
        }
        code, resp = _post_conversation_turn(base, headers, body, i, written)
        if code != 0:
            return code
        reason = str(resp.get("reason") or "")
        if reason == "logging_disabled":
            return _recording_off(namespace, written)
        if reason == "duplicate" or resp.get("stored") is False:
            skipped += 1  # already stored, or removed meanwhile: not a new turn
        else:
            written += 1
        # Pace to avoid hammering CH's async-insert queue on large transcripts.
        if i % 30 == 29:
            time.sleep(0.5)

    print(
        f"✓ ingested {written} turns into thread {thread_id} on {namespace}"
        + (f" ({skipped} already stored)" if skipped else "")
    )
    return 0


def _cmd_ingest_transcript(args: argparse.Namespace) -> int:
    """Read a chat history file or local sessions and POST each turn to the server.

    Sources:
      - --discover: list local Claude Code (`~/.claude/projects/`) and Codex
        (`~/.codex/sessions/`) sessions by project, writing nothing.
      - --project: import those sessions through `conversation.import`.
      - .zip: Claude or ChatGPT account data export archive, through
        `conversation.import`.
      - .jsonl: Claude Code or Codex session transcript.
      - .json: an array of {role, content} objects.
      - .md (default): markdown with `# user` / `# assistant` H1 headers;
        content is everything between two headers.
    """
    import json as _json
    import re

    if getattr(args, "discover", False):
        return _discover_local_projects(args)

    if getattr(args, "project", None) and getattr(args, "file", None):
        print("ERROR: --project and --file cannot be used together.", file=sys.stderr)
        return 4

    if getattr(args, "list", False) and getattr(args, "file", None):
        # Listing reads only the local archive: it needs no token or namespace.
        listed = Path(args.file).expanduser().resolve()
        if not listed.is_file():
            print(f"ERROR: file not found: {listed}", file=sys.stderr)
            return 3
        if listed.suffix.lower() != ".zip":
            print(
                "ERROR: --list, --title, --since, --until and --select require a .zip export.",
                file=sys.stderr,
            )
            return 4
        return _ingest_export_zip(args, listed, "")

    token, source = resolve_token(args.token)
    if refused_for_agent(source):
        return 2
    if not token and not getattr(args, "dry_run", False):
        print(
            "ERROR: --token is required (or set LOOM_API_KEY, or save one to ~/.loom/token). "
            "Mint one with `loom mint-token --subject you@x --org default "
            "--namespaces my-ns --roles writer`.",
            file=sys.stderr,
        )
        return 2
    if (
        not getattr(args, "dry_run", False)
        and not str(getattr(args, "namespace", "") or "").strip()
    ):
        print("ERROR: --namespace is required when ingesting.", file=sys.stderr)
        return 2

    if getattr(args, "project", None) and not getattr(args, "file", None):
        return _ingest_local_sessions(args, token or "")
    if not getattr(args, "file", None):
        print(
            "ERROR: pass --file <path>, --discover, or --project <name>.",
            file=sys.stderr,
        )
        return 2

    src = Path(args.file).expanduser().resolve()
    if not src.is_file():
        print(f"ERROR: file not found: {src}", file=sys.stderr)
        return 3
    if src.suffix.lower() == ".zip":
        return _ingest_export_zip(args, src, token)
    if getattr(args, "list", False) or any(
        str(getattr(args, name, "") or "").strip() for name in ("title", "since", "until", "select")
    ):
        print(
            "ERROR: --list, --title, --since, --until and --select require a .zip export.",
            file=sys.stderr,
        )
        return 4

    turns: list[dict[str, str]] = []
    suffix = src.suffix.lower()
    if suffix == ".jsonl":
        session = parse_jsonl_session(src)
        if session is not None:
            turns = [
                {
                    "role": t.role,
                    "content": redact_secrets(t.content, token),
                    "timestamp": t.timestamp,
                }
                for t in session.turns
            ]
    elif suffix == ".json":
        raw = src.read_text(encoding="utf-8")
        try:
            parsed = _json.loads(raw)
        except _json.JSONDecodeError as e:
            print(f"ERROR: invalid JSON in {src}: {e}", file=sys.stderr)
            return 4
        if not isinstance(parsed, list):
            print(
                "ERROR: JSON must be a top-level array of {role, content} objects",
                file=sys.stderr,
            )
            return 4
        for i, item in enumerate(parsed):
            if not isinstance(item, dict) or "role" not in item or "content" not in item:
                print(f"ERROR: item {i} missing role/content", file=sys.stderr)
                return 4
            turns.append({"role": str(item["role"]), "content": str(item["content"])})
    else:
        raw = src.read_text(encoding="utf-8")
        # Markdown H1-split, permissive on case + leading whitespace.
        header_re = re.compile(r"^\s*#\s*(user|assistant|system|tool)\s*$", re.IGNORECASE)
        current_role: str | None = None
        current_body: list[str] = []
        for line in raw.splitlines():
            m = header_re.match(line)
            if m:
                if current_role is not None and current_body:
                    turns.append(
                        {
                            "role": current_role,
                            "content": "\n".join(current_body).strip(),
                        }
                    )
                current_role = m.group(1).lower()
                current_body = []
            elif current_role is not None:
                current_body.append(line)
        if current_role is not None and current_body:
            turns.append({"role": current_role, "content": "\n".join(current_body).strip()})

    turns = [t for t in turns if t["content"].strip()]
    if not turns:
        expected = (
            "Expected a Claude Code or Codex JSONL session file."
            if suffix == ".jsonl"
            else "Expected JSON array of {role, content} or markdown with "
            "`# user` / `# assistant` headers."
        )
        print(
            f"ERROR: no valid turns parsed from {src}. {expected}",
            file=sys.stderr,
        )
        return 5

    thread_id = args.thread_id or _default_thread_id(src)
    msg_ids = _turn_msg_ids(turns)

    if args.dry_run:
        # Counts and sizes only: the transcript text stays out of the terminal
        # and whatever log captures it.
        print(f"would ingest {len(turns)} turns into thread {thread_id}")
        for i, t in enumerate(turns):
            print(f"  [{i}] {len(t['content'].encode('utf-8'))} bytes")
        return 0

    base = args.server_url.rstrip("/")
    # The token's org, like memory-search: authz checks the body's org against it.
    org = args.org or str(jwt_claims(token).get("org") or "") or "dev"
    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }
    if suffix == ".jsonl":
        return _import_session_file(args, base, headers, org, thread_id, turns, msg_ids)
    return _append_turns(args, base, headers, org, thread_id, turns, msg_ids)


def _cmd_set_host(args: argparse.Namespace) -> int:
    """Write LOOM_PLATFORM_ADMINS into the operator's .env so the designated
    hosts auto-promote to platform_admin on next login. Idempotent.

    An email promotes an SSO (OIDC) sign-in with that verified email; a login
    handle (the namespace a person signed up with) promotes that password
    account. Requires a container restart to take effect (the docker compose
    command is printed).
    """
    from server.core.naming import validate_namespace_name

    # Split on commas + flatten + lowercase + dedupe, rejecting anything that
    # is neither an email nor a login handle.
    raw: list[str] = []
    for token in args.emails:
        raw.extend(part.strip() for part in token.split(",") if part.strip())
    incoming: list[str] = []
    for e in raw:
        low = e.lower()
        if "@" in low:
            valid = "." in low.split("@", 1)[1]
        else:
            try:
                validate_namespace_name(low)
                valid = True
            except ValueError:
                valid = False
        if not valid:
            print(f"ERROR: not an email or a login handle: {e!r}", file=sys.stderr)
            return 2
        if low not in incoming:
            incoming.append(low)

    env_path = Path(args.env_file).expanduser().resolve()
    lines: list[str] = []
    if env_path.exists():
        lines = env_path.read_text(encoding="utf-8").splitlines()
    elif not args.dry_run:
        env_path.parent.mkdir(parents=True, exist_ok=True)

    # Locate the LOOM_PLATFORM_ADMINS line; track its value so --append unions.
    key = "LOOM_PLATFORM_ADMINS"
    existing_value = ""
    found_idx = -1
    for i, raw_line in enumerate(lines):
        s = raw_line.lstrip()
        if s.startswith("#"):
            continue
        if "=" not in s:
            continue
        k, _, v = s.partition("=")
        if k.strip() == key:
            found_idx = i
            existing_value = v.strip().strip('"').strip("'")
            break

    if args.append and existing_value:
        existing: list[str] = []
        for part in existing_value.split(","):
            t = part.strip().lower()
            if t and t not in existing:
                existing.append(t)
        final = existing[:]
        for e in incoming:
            if e not in final:
                final.append(e)
    else:
        final = incoming

    new_line = f"{key}={','.join(final)}"

    if args.dry_run:
        print(f"would write to: {env_path}")
        print(f"  old: {key}={existing_value or '(unset)'}")
        print(f"  new: {new_line}")
        return 0

    if found_idx >= 0:
        lines[found_idx] = new_line
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append("# Operators of this Loom — promoted to platform_admin at their next login.")
        lines.append(new_line)

    text = "\n".join(lines)
    write_private(env_path, text if text.endswith("\n") else text + "\n")

    print(f"✓ wrote {key} → {env_path}")
    print(f"  hosts: {', '.join(final)}")
    print("  next: restart Loom so the new env is picked up:")
    print(
        "    docker compose --env-file .env -f compose.yaml -f dev/docker-compose.dev.yml"
        " --profile bundled up -d --force-recreate loom"
    )
    print(
        "  then have each host sign out and back in to the dashboard"
        " to mint a fresh platform_admin JWT."
    )
    return 0


def _add_memory_search_parser(sub: Any) -> None:
    """`loom memory-search` and its flags."""
    p_msearch = sub.add_parser(
        "memory-search",
        help=(
            "Run a memory.search from the shell. Default human output; "
            "--json-agent emits a structured envelope agents can pipe "
            "through (a `{command, results}` JSON shape)."
        ),
    )
    p_msearch.add_argument(
        "--server-url",
        default=default_base_url(),
        help=f"Loom server URL (default: LOOM_BASE_URL, then ~/.loom/config.json url, else "
        f"{DEFAULT_BASE_URL}).",
    )
    p_msearch.add_argument(
        "--token",
        default=None,
        help="JWT (default: LOOM_API_KEY, then the LOOM_API_KEY_FILE file, then "
        "~/.loom/config.json token, else ~/.loom/token; for an agent, LOOM_CLIENT_ID with "
        "a workload token, only this flag or LOOM_API_KEY).",
    )
    p_msearch.add_argument("--org", default="", help="default: the token's org, else dev")
    p_msearch.add_argument("--namespace", required=True, help="Namespace to search.")
    p_msearch.add_argument(
        "--agent", default="cli", help="Agent identifier sent with the search (default cli)."
    )
    p_msearch.add_argument(
        "--user-id",
        default="-",
        help="User to filter the search by (default '-' leaves the user filter unset, "
        "so rows written for any user can match).",
    )
    p_msearch.add_argument("--query", required=True, help="Text to search for.")
    p_msearch.add_argument(
        "--top-k", type=int, default=10, help="Number of results to print (default 10)."
    )
    p_msearch.add_argument(
        "--search-mode",
        default="bm25_hybrid",
        help="semantic, lexical, hybrid, bm25_hybrid, related, graph, rrf or temporal "
        "(default bm25_hybrid).",
    )
    p_msearch.add_argument(
        "--namespace-scope",
        choices=["this", "all_mine", "taken_up"],
        default=None,
        help="Namespaces to read: this (the addressed one), all_mine (also your own "
        "namespaces) or taken_up (the addressed one, and up to three hits from the "
        "namespaces you took up, printed after it). Default: the deployment's.",
    )
    p_msearch.add_argument(
        "--reviewed-only",
        action="store_true",
        help="only rows a person other than the writer verified at their current text",
    )
    p_msearch.add_argument(
        "--json-agent",
        action="store_true",
        help="Emit `{command, query, results, taken_up_results}` JSON envelope on stdout "
        "for agent pipelines (Aider, Continue, OpenCode, etc.).",
    )
    p_msearch.set_defaults(func=_cmd_memory_search)


def _add_shell_client_parsers(sub: Any) -> None:
    """The shell clients of a running server: `ingest-transcript`, `memory-search`
    and `set-host`."""
    p_ingest = sub.add_parser(
        "ingest-transcript",
        help=(
            "Ingest a chat-history file (markdown / JSON into one thread, or "
            "Claude / ChatGPT account export .zip archives into per-conversation "
            "threads), or this machine's Claude Code and Codex sessions "
            "(--discover, --project). Generic ingest for tools without an MCP integration "
            "(Aider, Continue.dev, JetBrains AI, anything else): export the chat "
            "→ run this command → the thread shows in the dashboard's Conversations."
        ),
    )
    p_ingest.add_argument(
        "--server-url",
        default=default_base_url(),
        help=f"Loom server URL (default LOOM_BASE_URL, else {DEFAULT_BASE_URL}).",
    )
    p_ingest.add_argument(
        "--token",
        default=None,
        help="JWT to authenticate with. Defaults to LOOM_API_KEY, then ~/.loom/token.",
    )
    p_ingest.add_argument("--org", default="", help="default: the token's org, else dev")
    p_ingest.add_argument(
        "--namespace",
        default="",
        help="Namespace to ingest the thread into (required unless --discover or --dry-run).",
    )
    p_ingest.add_argument(
        "--agent",
        default="ingest-cli",
        help="Agent identifier on the conversation rows (default ingest-cli).",
    )
    p_ingest.add_argument(
        "--thread-id",
        default=None,
        help="Thread to append to (default: a hash of the file's resolved path, so "
        "re-ingesting an edited file adds only its new turns).",
    )
    p_ingest.add_argument(
        "--file",
        default=None,
        help="Path to the transcript file: Claude Code or Codex .jsonl, markdown "
        "(`# user` / `# assistant`), JSON array of {role, content} objects, or a "
        "Claude/ChatGPT export .zip.",
    )
    p_ingest.add_argument(
        "--discover",
        action="store_true",
        help="List local Claude Code and Codex sessions by project (count, date range, "
        "size) and exit without writing.",
    )
    p_ingest.add_argument(
        "--project",
        action="append",
        default=[],
        help="Import the local Claude Code / Codex sessions of this project: its folder "
        "name, or its full path as --discover prints it (repeatable). Sessions another "
        "agent already logged, and files written in the last few minutes, are skipped.",
    )
    p_ingest.add_argument(
        "--newest",
        type=int,
        default=0,
        help="For local session imports: import at most the N newest matching sessions.",
    )
    p_ingest.add_argument(
        "--yes",
        action="store_true",
        help="Skip the interactive confirmation prompt for local session imports.",
    )
    p_ingest.add_argument(
        "--list",
        action="store_true",
        help="For .zip exports: detect the format, list conversations by title, "
        "date and message count, and exit without writing.",
    )
    p_ingest.add_argument(
        "--title",
        default="",
        help="For .zip exports: filter conversations whose title contains this text.",
    )
    p_ingest.add_argument(
        "--since",
        default="",
        help="For .zip exports: filter conversations on or after this date (YYYY-MM-DD).",
    )
    p_ingest.add_argument(
        "--until",
        default="",
        help="For .zip exports: filter conversations on or before this date (YYYY-MM-DD).",
    )
    p_ingest.add_argument(
        "--select",
        default="",
        help="For .zip exports: conversations to import (all, 1,3-5, or conversation IDs).",
    )
    p_ingest.add_argument(
        "--dry-run",
        action="store_true",
        help="Parse and print the turn count and each turn's size in bytes "
        "(never its text) without writing anything.",
    )
    p_ingest.set_defaults(func=_cmd_ingest_transcript)

    _add_memory_search_parser(sub)

    p_host = sub.add_parser(
        "set-host",
        help=(
            "Designate the Loom host(s) for this deployment. Writes the "
            "given login handle(s) or email(s) to LOOM_PLATFORM_ADMINS in the "
            ".env (--env-file, default ./.env): a handle promotes that password "
            "account to platform_admin, an email promotes an SSO sign-in with "
            "that verified email. Multiple OK (on-call rotation, co-operators, "
            "etc.). Re-login required after to pick up the role."
        ),
    )
    p_host.add_argument(
        "emails",
        nargs="+",
        help="Operator login handle(s) or SSO email(s). Comma-separated also works. Replaces "
        "the existing LOOM_PLATFORM_ADMINS list — pass --append to "
        "extend instead.",
    )
    p_host.add_argument(
        "--env-file",
        default=".env",
        help="Path to the .env to update (default: .env at cwd).",
    )
    p_host.add_argument(
        "--append",
        action="store_true",
        help="Add to the existing host list instead of replacing it.",
    )
    p_host.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would change without writing.",
    )
    p_host.set_defaults(func=_cmd_set_host)
