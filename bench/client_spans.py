"""Check source shown by a benchmark client against its pinned Git checkout."""

from __future__ import annotations

import json
import re
import shlex
import subprocess
from pathlib import Path
from typing import Any

from bench.graph_spans import GRAPH_OPS, boundary_lines, direct_read, graph_reply

Row = dict[str, Any]
_PREFIX = re.compile(r"^(?:mcp__(?:loom|plugin_clickhouse-loom_loom)__)?loom_code_(.+)$")
_NUMBERED = re.compile(r"^\s*([1-9]\d*)(?:\t|→| )(.*)$")


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list) and len(content) == 1:
        block = content[0]
        if isinstance(block, dict) and block.get("type") == "text":
            return _text(block.get("text"))
    raise ValueError("missing rendered text")


def _lines(text: str) -> list[str]:
    # Git line numbers advance on LF, including when the file contains Unicode separators.
    if not text:
        return []
    return [line.removesuffix("\r") for line in text.removesuffix("\n").split("\n")]


def _command(command: str, content: str) -> tuple[str, int, str]:
    """Recognize single-file literal reads. Never run a command from the stream."""
    args = shlex.split(command)
    if (
        len(args) == 3
        and args[0].split("/")[-1] in ("sh", "bash", "zsh")
        and args[1] in ("-c", "-lc")
    ):
        args = shlex.split(args[2])
    if len(args) == 2 and args[0] == "cat":
        return args[1], 1, content
    if len(args) == 4 and args[:2] == ["sed", "-n"]:
        match = re.fullmatch(r"([1-9]\d*)(?:,[1-9]\d*)?p", args[2])
        if match:
            return args[3], int(match[1]), content
    raise ValueError("unknown command")


def _numbered(content: str) -> tuple[int, str]:
    lines: list[str] = []
    first = 0
    # Keep CR bytes until the final numbered row has been checked against Git.
    for line in content.removesuffix("\n").split("\n"):
        match = _NUMBERED.fullmatch(line)
        if not match:
            if line.startswith("<system-reminder>"):
                break
            raise ValueError("unrecognized read output")
        number = int(match[1])
        if not lines:
            first = number
        if number != first + len(lines):
            raise ValueError("noncontiguous read")
        lines.append(match[2])
    if not lines:
        raise ValueError("missing numbered source")
    return first, "\n".join(lines) + "\n"


class Spans:
    """One checkout, one client session. Only ordinal aliases for files leave the collector."""

    def __init__(self, checkout: Path, context: Row) -> None:
        revision = context["revision"]
        self.scope = {key: context.get(key) for key in ("repo", "namespace")}
        self.root = checkout.resolve()
        if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", revision) or (
            self._git("rev-parse", "--verify", "HEAD").strip() != revision
        ):
            raise ValueError("checkout must be at the full revision")
        self.revision = revision
        self.events: list[Row] = []
        self.unknown = 0
        self.rereads = 0
        self._files: dict[str, str] = {}
        self._blobs: dict[str, str] = {}
        self._shown: dict[str, list[tuple[int, int, int]]] = {}
        self._local: dict[str, list[tuple[int, int]]] = {}
        self.turn = 1
        self.same_turn_rereads = 0
        self.local_repeats = 0
        self.prior_turn_rereads = 0

    def next_turn(self) -> None:
        """Keep verified aliases and visible ranges. Each receipt owns its event list."""
        self.turn += 1
        self.events = []
        self.rereads = 0
        self.unknown = 0
        self.same_turn_rereads = 0
        self.local_repeats = 0
        self.prior_turn_rereads = 0

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "--no-lazy-fetch", "--literal-pathspecs", *args],
            cwd=self.root,
            capture_output=True,
            check=True,
            timeout=5,
        ).stdout.decode()

    def reset(self) -> None:
        self._shown.clear()
        self._local.clear()
        self.events.append({"kind": "reset"})

    def _source(self, path: str, local: bool) -> tuple[str, str]:
        if not isinstance(path, str) or not path or ".." in Path(path).parts:
            raise ValueError("invalid file path")
        path = (self.root / path).relative_to(self.root).as_posix()
        entry = self._git("ls-tree", "-z", "-l", self.revision, "--", path)
        meta, _, name = entry.partition("\t")
        mode, kind, blob, size = meta.split()
        if mode not in ("100644", "100755") or kind != "blob" or name != path + "\0":
            raise ValueError("expected one tracked file")
        if int(size) > 4 * 1024 * 1024:
            raise ValueError("oversized source")
        if local:
            self._git(
                "diff", "--quiet", "--no-ext-diff", "--no-textconv", self.revision, "--", path
            )
        self._blobs.setdefault(blob, str(len(self._blobs)))
        return self._blobs[blob], self._git("cat-file", "blob", blob)

    def _verified(self, path: str, start: int, end: int) -> None:
        """Observe only the physical lines verified against the pinned file."""

    def _record(
        self,
        path: str,
        start: int,
        end: int,
        text: str,
        *,
        local: bool,
        stripped: bool = False,
        native_read: bool = False,
    ) -> None:
        if not isinstance(path, str) or not isinstance(text, str):
            raise ValueError("missing path or body")
        if type(start) is not int or type(end) is not int or not 1 <= start <= end:
            raise ValueError("invalid source range")
        blob, source = self._source(path, local)
        lines = _lines(source)
        # Read can number the empty field after a final LF. Its preceding rows
        # must reach the end of the blob verbatim, including that LF.
        if (
            native_read
            and start < end == len(lines) + 1
            and text.endswith("\n\n")
            and (source == text[:-1] if start == 1 else source.endswith("\n" + text[:-1]))
        ):
            text = text[:-1]
            end -= 1
        expected = lines[start - 1 : end]
        if stripped:
            expected = [line.strip() for line in expected]
        if end > len(lines) or expected != _lines(text):
            raise ValueError("body does not match revision")
        path = (self.root / path).relative_to(self.root).as_posix()
        self._verified(path, start, end)
        file = self._files.setdefault(path, str(len(self._files)))
        self.events.append(
            {
                "kind": "read" if local else "delivered",
                "path": file,
                "repo": "checkout",
                "blob": blob,
                "revision": self.revision,
                "start": start,
                "end": end,
            }
        )
        if local:
            # Native reads can repeat without a single code tool participating.
            previous = self._local.setdefault(file, [])
            self.local_repeats += any(start <= hi and lo <= end for lo, hi in previous)
            previous.append((start, end))
            overlaps = {
                turn == self.turn
                for lo, hi, turn in self._shown.get(file, [])
                if start <= hi and lo <= end
            }
            self.rereads += bool(overlaps)
            self.same_turn_rereads += True in overlaps
            self.prior_turn_rereads += False in overlaps
        else:
            self._shown.setdefault(file, []).append((start, end, self.turn))

    def _check_scope(self, source: Row) -> None:
        if source.get("namespaces") or any(
            source.get(key) and source[key] != expected for key, expected in self.scope.items()
        ):
            raise ValueError("index scope differs")

    def _source_lines(self, row: Row, source: str, *, full: bool) -> None:
        lines = _lines(source)
        if not lines:
            raise ValueError("missing numbered lines")
        first, sep, _ = lines[0].partition("\t")
        if not sep or not first.isdecimal():
            raise ValueError("invalid source prefix")
        start = int(first)
        end = start + len(lines) - 1
        if not row["start_line"] <= start <= end <= row["end_line"] or (
            full and (start, end) != (row["start_line"], row["end_line"])
        ):
            raise ValueError("numbered source outside declaration")
        body = []
        for n, line in enumerate(lines, start):
            prefix = f"{n}\t"
            if not line.startswith(prefix):
                raise ValueError("noncontiguous source")
            body.append(line[len(prefix) :])
        self._record(row["path"], start, end, "\n".join(body) + "\n", local=False)

    def _flow(self, flow: Row) -> None:
        self._check_scope(flow)
        if flow["head"] != self.revision:
            raise ValueError("flow revision differs")
        for row in flow.get("symbols", []) + flow.get("siblings", []):
            self._check_scope(row)
            if row.get("source"):
                if (
                    row["indexed_commit"] != self.revision
                    or row.get("outline_only")
                    or flow.get("source_mode") == "local_read"
                ):
                    raise ValueError("unverified flow source")
                self._source_lines(row, row["source"], full=False)
        for site in boundary_lines(flow, flow=True):
            # A failed walk can show the dispatch line of a frontier symbol
            # outside every numbered window. The owner still needs a file stamp.
            owners = flow.get("symbols", []) + flow.get("frontier", [])
            matching = [r for r in owners if r.get("id") == site["owner"]]
            if (
                not matching
                or flow.get("source_mode") == "local_read"
                or flow.get("status") not in ("found", "no_path", "limit", "same_endpoint")
            ):
                raise ValueError("missing flow owner")
            n = site["line"]
            for owner in matching:
                self._check_scope(owner)
                if (
                    owner["path"] != site["path"]
                    or owner["indexed_commit"] != self.revision
                    or type(owner["start_line"]) is not int
                    or type(owner["end_line"]) is not int
                    or not 1 <= owner["start_line"] <= n <= owner["end_line"]
                    or owner.get("outline_only")
                    or owner.get("source_unavailable")
                ):
                    raise ValueError("unverified flow boundary")
            self._record(site["path"], n, n, site["snippet"], local=False)

    def _body(self, row: Row, *, numbered: bool = False) -> None:
        self._check_scope(row)
        if not row.get("body"):
            return
        if row.get("commit", self.revision) != self.revision or row.get("elided"):
            raise ValueError("unverified body")
        if numbered:
            self._source_lines(row, row["body"], full=True)
            return
        self._record(row["path"], row["start_line"], row["end_line"], row["body"], local=False)

    def _matches(self, row: Row) -> None:
        # A search place can carry individual lines instead of a body.
        for snippet in row["lines"]:
            match = re.fullmatch(r"([1-9]\d*): (.+)", snippet)
            if not match:
                raise ValueError("unnumbered search line")
            line = int(match[1])
            if not row.get("start_line", 1) <= line <= row.get("end_line", line):
                raise ValueError("search line outside result")
            self._record(row["path"], line, line, match[2], local=False, stripped=True)

    def _example(self, site: Row) -> None:
        # A budget can retain a location without its excerpt.
        if "context" not in site:
            return
        self._check_scope(site)
        context = site["context"]
        self._check_scope(context)
        if context["commit"] != self.revision or context.get("path", site["path"]) != site["path"]:
            raise ValueError("example source differs")
        self._record(
            site["path"], context["start_line"], context["end_line"], context["text"], local=False
        )

    def _unstamped(self, op: str, args: Row, data: Row) -> None:
        raise ValueError("no revision")

    def _graph(self, op: str, args: Row, data: Row) -> None:
        graph_reply(op, args, data)
        if "as_of" not in data:
            self._unstamped(op, args, data)
        for site in boundary_lines(data):
            self._record(site["path"], site["line"], site["line"], site["snippet"], local=False)

    def _answer(self, op: str, args: Row, content: str) -> None:
        data = json.loads(content)
        for source in (args, data, data.get("as_of", {})):
            self._check_scope(source)
        if args.get("expected_commit", "") not in ("", self.revision):
            raise ValueError("continuation revision differs")
        if "as_of" in data:
            if data["as_of"].get("stale"):
                raise ValueError("stale source")
            commit = data["as_of"]["commit"]
            if commit != self.revision and (
                commit != self.revision[:9]
                or self._git("rev-parse", "--verify", commit).strip() != self.revision
            ):
                raise ValueError("index revision differs")
        if op == "read":
            if data.get("bundle"):
                raise ValueError("unmeasured bundle")
            for row in data["results"]:
                self._check_scope(row)
                if not row.get("windows"):
                    if row.get("status") in ("not_indexed", "out_of_range", "unavailable"):
                        continue
                    raise ValueError("missing read windows")
                for window in row["windows"]:
                    if row["indexed_commit"] != self.revision:
                        raise ValueError("file revision differs")
                    self._record(
                        row["path"],
                        window["start_line"],
                        window["end_line"],
                        window["text"],
                        local=False,
                    )
        elif op in GRAPH_OPS:
            self._graph(op, args, data)
        elif op == "edit_context" and data.get("flow"):
            if data.get("definitions") or data.get("read_sources"):
                raise ValueError("mixed flow and edit sources")
            direct_read(args, data, data["flow"])
            self._flow(data["flow"])
        elif op in ("symbol", "edit_context", "search"):
            numbered = op != "search" and args.get("source_mode") == "numbered"
            rows = data["results" if op == "search" else "definitions"]
            budget = data.get("edit_budget")
            if budget is not None:
                # Only the single edit target inherits this file revision.
                if (
                    op != "edit_context"
                    or len(rows) != 1
                    or budget.get("source_unverified")
                    or budget["indexed_commit"] != self.revision
                ):
                    raise ValueError("unverified edit")
            elif "as_of" not in data:
                self._unstamped(op, args, data)
            for row in rows:
                self._body(row, numbered=numbered)
                if op == "search" and "lines" in row:
                    self._matches(row)
                for site in row.get("examples", []):
                    self._example(site)
                    if site.get("via"):
                        self._example(site["via"])
            for row in data.get("read_sources", []):
                if row["commit"] != self.revision:
                    raise ValueError("related source revision differs")
                self._body(row, numbered=numbered)
        else:
            raise ValueError("unsupported source format")

    def result(self, name: str, args: Row, content: Any) -> None:
        """Inspect only completed calls and their inline client results."""
        try:
            if name in ("Edit", "Write", "MultiEdit", "NotebookEdit", "file_change"):
                self.reset()
            elif name in ("Read", "Bash", "command_execution"):
                if name == "Read":
                    path = args["file_path"]
                    start, text = _numbered(_text(content))
                else:
                    path, start, text = _command(args["command"], _text(content))
                self._record(
                    path,
                    start,
                    start + len(_lines(text)) - 1,
                    text,
                    local=True,
                    native_read=name == "Read",
                )
            elif match := _PREFIX.fullmatch(name):
                self._answer(match[1], args, _text(content))
            elif name.startswith("mcp__") or name in (
                "Grep",
                "Agent",
                "Task",
                "loom_op",
                "collab_tool_call",
            ):
                raise ValueError("unknown source coverage")
        except (
            ValueError,
            RecursionError,
            KeyError,
            TypeError,
            AttributeError,
            OSError,
            subprocess.SubprocessError,
        ):
            # An omitted, spilled or changed file must not manufacture a zero.
            self.missing()

    def missing(self) -> None:
        self.unknown += 1
        self.reset()
