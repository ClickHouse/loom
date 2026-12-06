"""Read-only discovery and parsing for local Claude Code and Codex sessions.

Scans `~/.claude/projects/<project>/*.jsonl` and `~/.codex/sessions/**/*.jsonl`
without modifying or deleting any source files. Discovery reads only each file's
first lines and its tail, so listing every session costs no memory per turn; a
session's turns are parsed only once it is selected for import.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from server.cli._transcript_exports import (
    ExportTurn,
    normalize_turn_timestamps,
    parse_epoch_ts,
    parse_iso_ts,
    sanitize_display_title,
)

SessionSource = Literal["claude-code", "codex"]

# A user turn that opens with a tag is client-injected (`<system-reminder>`,
# `<command-name>`, `<bash-stdout>`, `<local-command-caveat>`, Codex's
# `<environment_context>`), not something the user typed. The plugins' live
# capture drops any user text that starts with `<`; an import keeps text such as
# "< 10ms p99", which is no tag.
_HARNESS_TAG_RE = re.compile(r"^<[A-Za-z][\w-]*(?:\s[^>]*)?>")
# A row the client wrote itself (`isMeta`) carrying a hook's feedback, which the
# user did not say. Other `isMeta` rows, such as the body of a slash command or a
# skill the user invoked, stay: one can be the session's only prompt.
_HOOK_FEEDBACK_RE = re.compile(r"^[\w:]+ hook feedback:")
_IMAGE_LINE_RE = re.compile(r"^\[image: .*\]$")
# Codex injects the repository's AGENTS.md as a user message.
_CODEX_AGENTS_MD_PREFIX = "# AGENTS.md instructions for"
# A file written this recently may be a session still running; the plugin
# captures it at its end.
ACTIVE_WINDOW = timedelta(minutes=5)
# Discovery reads at most this many leading lines for the session id and cwd,
# and this many trailing bytes for the last timestamp.
_HEAD_LINES = 200
_TAIL_BYTES = 64 * 1024


@dataclass(frozen=True)
class SessionFile:
    """One session file found on disk, without its turns."""

    session_id: str
    source: SessionSource
    project: str
    project_key: str
    path: Path
    size_bytes: int
    started_at: datetime | None
    ended_at: datetime | None
    modified_at: datetime | None

    @property
    def project_name(self) -> str:
        """The project's folder name, as the plugins' `project:` tag names it."""
        return Path(self.project).name or self.project

    def is_active(self, now: datetime) -> bool:
        return self.modified_at is not None and now - self.modified_at < ACTIVE_WINDOW


@dataclass(frozen=True)
class LocalSession:
    """A session file with its parsed turns."""

    file: SessionFile
    turns: tuple[ExportTurn, ...]


@dataclass(frozen=True)
class ProjectSummary:
    """Aggregated `--discover` summary for one project + source."""

    source: SessionSource
    project: str
    session_count: int
    total_bytes: int
    earliest: datetime | None
    latest: datetime | None


def _parse_ts(raw: Any) -> datetime | None:
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return parse_epoch_ts(raw)
    return parse_iso_ts(raw)


def _block_text(block: Any) -> str:
    """The plugins' `blockText`: a text block's text, an image's placeholder."""
    if isinstance(block, str):
        return block
    if not isinstance(block, dict):
        return ""
    btype = block.get("type")
    if btype in ("text", "input_text", "output_text"):
        txt = block.get("text")
        return txt if isinstance(txt, str) else ""
    if btype == "image":
        raw_src = block.get("source")
        src: dict[str, Any] = raw_src if isinstance(raw_src, dict) else {}
        media = src.get("media_type")
        url = src.get("url")
        where = f" {url}" if src.get("type") == "url" and isinstance(url, str) else ""
        return f"[image: {media if isinstance(media, str) and media else 'image'}{where}]"
    return ""


def _content_text(content: Any) -> str:
    """The plugins' `contentText`, so an imported turn holds the text a captured one does."""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(t for t in (_block_text(b).strip() for b in content) if t)


def _tool_image_turn(content: list[Any]) -> str | None:
    """The plugins' `toolImageTurn`: one placeholder for the images tool results hold."""
    n = sum(
        1
        for block in content
        if isinstance(block, dict)
        and block.get("type") == "tool_result"
        and isinstance(block.get("content"), list)
        for item in block["content"]
        if isinstance(item, dict) and item.get("type") == "image"
    )
    if not n:
        return None
    return f"[image: {n} image result{'' if n == 1 else 's'} returned by a tool]"


def _is_harness_text(text: str) -> bool:
    return bool(_HARNESS_TAG_RE.match(text)) or text.startswith(_CODEX_AGENTS_MD_PREFIX)


def _turn_msg_id(raw_id: Any, session_id: str, idx: int, role: str, content: str) -> str:
    if isinstance(raw_id, str) and raw_id.strip():
        cleaned = raw_id.strip()
        if len(cleaned) <= 128:
            return cleaned
        digest = hashlib.sha256(cleaned.encode()).hexdigest()[:32]
        return f"{cleaned[:95]}-{digest}"
    digest = hashlib.sha256(f"{session_id}|{idx}|{role}|{content}".encode()).hexdigest()[:32]
    return f"{session_id[:24]}-{digest}"


def _json_obj(line: str | bytes) -> dict[str, Any] | None:
    line = line.strip()
    if not line:
        return None
    try:
        obj = json.loads(line)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


def _iter_jsonl(path: Path) -> Iterator[dict[str, Any]]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                obj = _json_obj(raw)
                if obj is not None:
                    yield obj
    except OSError:
        return


def _head(path: Path) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for i, obj in enumerate(_iter_jsonl(path)):
        if i >= _HEAD_LINES:
            break
        out.append(obj)
    return out


def _last_ts(path: Path, size: int) -> datetime | None:
    """The newest timestamp among the file's trailing lines."""
    try:
        with path.open("rb") as fh:
            fh.seek(max(0, size - _TAIL_BYTES))
            tail = fh.read()
    except OSError:
        return None
    lines = tail.splitlines()
    if size > _TAIL_BYTES and lines:
        lines = lines[1:]  # the first line is likely cut
    for line in reversed(lines):
        obj = _json_obj(line)
        if obj is None:
            continue
        ts = _parse_ts(obj.get("timestamp"))
        if ts is not None:
            return ts
    return None


def _stat(path: Path) -> tuple[int, datetime | None]:
    try:
        st = path.stat()
    except OSError:
        return 0, None
    return st.st_size, datetime.fromtimestamp(st.st_mtime, tz=UTC)


def _first_str(objs: list[dict[str, Any]], key: str) -> str:
    for obj in objs:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _first_ts(objs: list[dict[str, Any]]) -> datetime | None:
    for obj in objs:
        ts = _parse_ts(obj.get("timestamp"))
        if ts is not None:
            return ts
    return None


def _session_file(
    path: Path,
    source: SessionSource,
    *,
    session_id: str,
    project: str,
    project_key: str,
    first: datetime | None,
) -> SessionFile:
    size, mtime = _stat(path)
    last = _last_ts(path, size)
    return SessionFile(
        session_id=session_id,
        source=source,
        project=project,
        project_key=project_key,
        path=path,
        size_bytes=size,
        started_at=first or last or mtime,
        # A last line longer than the tail read holds no whole timestamp.
        ended_at=last or mtime or first,
        modified_at=mtime,
    )


def scan_claude_code_file(path: Path, project_key: str = "") -> SessionFile:
    """Session id, project and time span of one `~/.claude/projects/<project>/*.jsonl`."""
    key = project_key or path.parent.name
    head = _head(path)
    return _session_file(
        path,
        "claude-code",
        # The plugins log a session under the id the client hands its hooks, the
        # transcript's `sessionId`; an import under the same id meets that thread.
        session_id=_first_str(head, "sessionId") or path.stem,
        project=_first_str(head, "cwd") or key,
        project_key=key,
        first=_first_ts(head),
    )


def scan_codex_file(path: Path) -> SessionFile:
    """Session id, project and time span of one `~/.codex/sessions/**/*.jsonl` rollout."""
    head = _head(path)
    meta: dict[str, Any] = next(
        (
            o["payload"]
            for o in head
            if o.get("type") == "session_meta" and isinstance(o.get("payload"), dict)
        ),
        {},
    )
    raw_id = meta.get("id")
    raw_cwd = meta.get("cwd")
    session_id = raw_id.strip() if isinstance(raw_id, str) else ""
    project = (raw_cwd.strip() if isinstance(raw_cwd, str) else "") or "codex"
    return _session_file(
        path,
        "codex",
        session_id=session_id or f"codex:{path.parent.name}:{path.stem}",
        project=project,
        project_key=project,
        first=_first_ts(head) or _parse_ts(meta.get("timestamp")),
    )


def _claude_turn(obj: dict[str, Any], session_id: str, idx: int) -> ExportTurn | None:
    otype = obj.get("type")
    # A subagent's own turns are not the conversation the user had.
    if otype not in ("user", "assistant") or obj.get("isSidechain"):
        return None
    msg = obj.get("message")
    if not isinstance(msg, dict):
        return None
    raw_content = msg.get("content")
    ts = _parse_ts(obj.get("timestamp"))
    uuid = obj.get("uuid")
    if otype == "user":
        if isinstance(raw_content, list) and any(
            isinstance(b, dict) and b.get("type") == "tool_result" for b in raw_content
        ):
            img = _tool_image_turn(raw_content)
            if img is None:
                return None
            return ExportTurn(
                msg_id=_turn_msg_id(uuid, session_id, idx, "tool", img),
                role="tool",
                content=img,
                ts=ts,
            )
        text = _content_text(raw_content).strip()
        if not text or _is_harness_text(text):
            return None
        if obj.get("isMeta") and _HOOK_FEEDBACK_RE.match(text):
            return None
        return ExportTurn(
            msg_id=_turn_msg_id(uuid, session_id, idx, "user", text),
            role="user",
            content=text,
            ts=ts,
        )
    text = _content_text(raw_content).strip()
    if not text:
        return None
    return ExportTurn(
        msg_id=_turn_msg_id(uuid, session_id, idx, "assistant", text),
        role="assistant",
        content=text,
        ts=ts,
    )


def _codex_turn(obj: dict[str, Any], session_id: str, idx: int) -> ExportTurn | None:
    payload = obj.get("payload")
    if obj.get("type") != "response_item" or not isinstance(payload, dict):
        return None
    role = payload.get("role")
    if payload.get("type") != "message" or role not in ("user", "assistant"):
        return None
    text = _content_text(payload.get("content")).strip()
    if not text or (role == "user" and _is_harness_text(text)):
        return None
    return ExportTurn(
        msg_id=_turn_msg_id(payload.get("id"), session_id, idx, role, text),
        role=role,
        content=text,
        ts=_parse_ts(obj.get("timestamp")),
    )


def load_session(file: SessionFile) -> LocalSession | None:
    """Parse the turns of a discovered session file; None when it holds none."""
    parse: Callable[[dict[str, Any], str, int], ExportTurn | None] = (
        _claude_turn if file.source == "claude-code" else _codex_turn
    )
    turns: list[ExportTurn] = []
    for obj in _iter_jsonl(file.path):
        turn = parse(obj, file.session_id, len(turns))
        if turn is not None:
            turns.append(turn)
    if not turns:
        return None
    return LocalSession(file=file, turns=tuple(normalize_turn_timestamps(turns, file.started_at)))


def find_local_sessions(
    *,
    claude_dir: Path | None = None,
    codex_dir: Path | None = None,
    source_filter: SessionSource | None = None,
) -> list[SessionFile]:
    """Every readable Claude Code and Codex session file on disk; symlinks are skipped."""
    c_root = claude_dir if claude_dir is not None else Path.home() / ".claude" / "projects"
    x_root = codex_dir if codex_dir is not None else Path.home() / ".codex" / "sessions"
    found: list[SessionFile] = []

    if source_filter in (None, "claude-code") and c_root.is_dir() and not c_root.is_symlink():
        try:
            proj_dirs = sorted(c_root.iterdir())
        except OSError:
            proj_dirs = []
        for proj_dir in proj_dirs:
            if proj_dir.is_symlink() or not proj_dir.is_dir():
                continue
            try:
                files = sorted(proj_dir.glob("*.jsonl"))
            except OSError:
                continue
            for jsonl in files:
                if not jsonl.is_symlink() and jsonl.is_file():
                    found.append(scan_claude_code_file(jsonl, project_key=proj_dir.name))

    if source_filter in (None, "codex") and x_root.is_dir() and not x_root.is_symlink():
        found.extend(scan_codex_file(jsonl) for jsonl in _walk_jsonl(x_root))

    return found


def _walk_jsonl(root: Path) -> Iterator[Path]:
    """`*.jsonl` files under `root`, never following a symlinked directory or file."""
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.is_symlink():
            continue
        if entry.is_dir():
            yield from _walk_jsonl(entry)
        elif entry.suffix == ".jsonl" and entry.is_file():
            yield entry


def summarize_projects(files: list[SessionFile]) -> list[ProjectSummary]:
    """Group discovered session files by `(source, project)` for `--discover`."""
    buckets: dict[tuple[SessionSource, str], list[SessionFile]] = {}
    for f in files:
        buckets.setdefault((f.source, f.project), []).append(f)

    floor = datetime.min.replace(tzinfo=UTC)
    summaries: list[ProjectSummary] = []
    for (source, project), group in sorted(
        buckets.items(),
        key=lambda kv: (max(f.ended_at or floor for f in kv[1]), kv[0][1]),
        reverse=True,
    ):
        starts = [f.started_at for f in group if f.started_at is not None]
        ends = [f.ended_at for f in group if f.ended_at is not None]
        summaries.append(
            ProjectSummary(
                source=source,
                project=project,
                session_count=len(group),
                total_bytes=sum(f.size_bytes for f in group),
                earliest=min(starts) if starts else None,
                latest=max(ends) if ends else None,
            )
        )
    return summaries


def format_size(num_bytes: int) -> str:
    """Human-readable byte size for `--discover` output."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KB"
    return f"{num_bytes / (1024 * 1024):.1f} MB"


def format_discovery_table(summaries: list[ProjectSummary]) -> str:
    """Format `--discover` project summaries as a terminal-safe table."""
    if not summaries:
        return "No Claude Code or Codex sessions found on this machine."
    total = sum(s.session_count for s in summaries)
    lines = [f"Discovered {total} session file(s) across {len(summaries)} project(s):"]
    for s in summaries:
        earliest = s.earliest.strftime("%Y-%m-%d") if s.earliest else "unknown"
        latest = s.latest.strftime("%Y-%m-%d") if s.latest else "unknown"
        date_range = earliest if earliest == latest else f"{earliest}..{latest}"
        lines.append(
            f"  {s.source:<11}  {sanitize_display_title(s.project)}  "
            f"({s.session_count} session(s), {date_range}, {format_size(s.total_bytes)})"
        )
    lines.append("Import one with --project <folder name or full path>.")
    return "\n".join(lines)


def _matches_project(f: SessionFile, needle: str) -> bool:
    """A full path matches that project exactly; a bare name matches its folder name."""
    if "/" in needle or "\\" in needle:
        want = str(Path(needle).expanduser()).rstrip("/\\")
        return f.project.rstrip("/\\") == want
    n = needle.lower()
    return f.project_name.lower() == n or f.project_key.lower() == n


def filter_sessions(
    files: list[SessionFile],
    *,
    projects: list[str],
    newest: int = 0,
    now: datetime | None = None,
) -> tuple[list[SessionFile], int]:
    """The files of the named projects, oldest first, at most the `newest` N.

    Files written within `ACTIVE_WINDOW` of `now` are left out as sessions that
    may still be running; the second value counts them.
    """
    needles = [p.strip() for p in projects if p.strip()]
    matched = [f for f in files if any(_matches_project(f, n) for n in needles)]
    current = now or datetime.now(UTC)
    floor = datetime.min.replace(tzinfo=UTC)
    ordered = sorted(
        (f for f in matched if not f.is_active(current)),
        key=lambda f: (f.ended_at or floor, f.session_id),
    )
    if newest > 0:
        ordered = ordered[-newest:]
    return ordered, sum(1 for f in matched if f.is_active(current))


# One `memory.set_from_messages` window, as the plugins send a session's turns: at
# most this many user and assistant turns, each cut to `_MSG_CHARS`, and at most
# `_WINDOW_CHARS` characters in all.
_WINDOW_TURNS = 200
_MSG_CHARS = 6000
_WINDOW_CHARS = 120_000
_MIN_TEXT_BYTES = 40


def extraction_windows(turns: Sequence[ExportTurn]) -> list[list[ExportTurn]]:
    """`turns` cut, in order, into runs whose user and assistant turns fit one
    extraction window. Tool turns ride in the run they fall in; every turn is in
    exactly one run, so a run's last turn can mark where its window ends."""
    windows: list[list[ExportTurn]] = []
    current: list[ExportTurn] = []
    said = chars = 0
    for t in turns:
        size = min(len(t.content), _MSG_CHARS) if t.role in ("user", "assistant") else 0
        if size and current and (said == _WINDOW_TURNS or chars + size > _WINDOW_CHARS):
            windows.append(current)
            current, said, chars = [], 0, 0
        current.append(t)
        if size:
            said += 1
            chars += size
    if current:
        windows.append(current)
    return windows


def window_messages(
    window: Sequence[ExportTurn], redact_fn: Callable[[str, int], str] | None = None
) -> list[dict[str, str]]:
    """The window's `memory.set_from_messages` messages, or [] when it is too
    little to extract: under two turns, no user turn, or under 40 bytes of text
    without image lines, as the plugins' `sessionMemoryBody` judges it."""
    said = [t for t in window if t.role in ("user", "assistant")]
    if len(said) < 2 or not any(t.role == "user" for t in said):
        return []
    said_bytes = sum(
        len("\n".join(ln for ln in t.content.split("\n") if not _IMAGE_LINE_RE.match(ln)).encode())
        for t in said
    )
    if said_bytes < _MIN_TEXT_BYTES:
        return []
    msgs: list[dict[str, str]] = []
    for t in said:
        text = redact_fn(t.content, _MSG_CHARS) if redact_fn else t.content[:_MSG_CHARS]
        entry: dict[str, str] = {"role": t.role, "content": text}
        if t.ts is not None:
            entry["timestamp"] = t.ts.isoformat()
        msgs.append(entry)
    return msgs
