"""The text of a request's working tree, parsed as the ingest parses it: what an answer reads
in place of the index rows of the files it holds. `pr_overlay` binds the calls of the same
files; both parse through one per-file cache.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from server.code.app.common import record_code_overlay
from server.code.app.index import pr_overlay as po
from server.code.domain.extract.chunker import _elide_bodies_rows, container_kinds
from server.code.domain.extract.py_notebooks import is_notebook_path, notebook_source
from server.code.domain.extract.registrations import Registration
from server.code.domain.index.overlay_merge import OverlayChange
from server.code.store.index.symbols import FUNCTION_KINDS

# A decorator or an annotation, up to the parenthesis that opens its arguments
_DECORATOR = r"@[\w$.:]*(?:(?:<[^()\n]*>)?\s*(?P<args>\())?"
_STATIC = re.compile(r"\bstatic\b")
# A brace, with the `namespace` of an unnamed one, or a line's end
_BRACES = re.compile(r"(?P<unnamed>\bnamespace\s*)?\{|\}|\n")


@dataclass(frozen=True, slots=True)
class SentFile:
    path: str
    lang: str
    # Those the symbols count, a notebook's of its code cells; a final newline starts one more
    lines: tuple[str, ...]
    code: tuple[str, ...]  # `lines` without their strings, comments and imports
    symbols: tuple[Any, ...]  # every kind, as the ingest parses them
    registrations: tuple[Registration, ...] | None = ()  # None: they could not be read

    def row(self, s: Any) -> dict[str, Any]:
        """One of `symbols` in the shape `CodeRepo.symbols_by_name` returns, tier
        `overlay`."""
        return {
            "tier": po.OVERLAY_TIER,
            "qualified_name": s.qualified_name,
            "symbol_id": s.id,
            "name": s.name,
            "kind": s.kind,
            "signature": s.signature,
            "return_type": s.return_type,
            "path": self.path,
            "start_line": int(s.start_line),
            "end_line": int(s.end_line),
            "doc_comment": s.doc_comment,
            "indexed_commit": "",
        }

    def body(self, start: int, end: int) -> str:
        """The lines `start`..`end`."""
        return "\n".join(self.lines[start - 1 : end])

    def skeleton(self, row: dict[str, Any]) -> str:
        """The doc comment of the container `row`, then its lines with the bodies of its
        functions elided, as the ingest chunks one."""
        at = (row["start_line"], row["qualified_name"])
        whole = next(s for s in self.symbols if (s.start_line, s.qualified_name) == at)
        inner = [
            s
            for s in self.symbols
            if s.kind in FUNCTION_KINDS
            and s.has_body
            and whole.start_line < s.start_line
            and s.end_line <= whole.end_line
        ]
        source = [f"{text}\n" for text in self.lines]
        doc = f"{whole.doc_comment}\n" if whole.doc_comment else ""
        return doc + "".join(_elide_bodies_rows(source, whole, inner, self.lang)[0])

    def name_line(self, row: dict[str, Any]) -> int:
        """The first line of the definition `row` whose code holds its name, which the compiler
        tier can give as its start; its start when none does."""
        return int(row["start_line"]) + self._before_name(row).count("\n")

    def file_local(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Those of the definitions `rows` that another file can have too, as another
        definition of the same name and id: in C and C++ a `main`, a `static` outside a class,
        or one in an unnamed namespace."""
        if self.lang != "cpp" or not rows:
            return []
        unnamed = self._unnamed_namespace_lines()
        kinds = container_kinds(self.lang)
        classes = {s.qualified_name for s in self.symbols if s.kind in kinds}
        return [
            r
            for r in rows
            if r["qualified_name"] == "main"
            or r["start_line"] in unnamed
            or (
                r["qualified_name"].rpartition("::")[0] not in classes
                and _STATIC.search(self._before_name(r))
            )
        ]

    def _unnamed_namespace_lines(self) -> set[int]:
        out: set[int] = set()
        opened: list[bool] = []  # of each open brace, whether it is an unnamed namespace's
        line = 1
        for m in _BRACES.finditer("\n".join(self.code)):
            line += m[0].count("\n")
            if m[0].endswith("{"):
                opened.append(m["unnamed"] is not None)
            elif m[0] == "}" and opened:
                opened.pop()
            if any(opened):
                out.add(line)
        return out

    def _before_name(self, row: dict[str, Any]) -> str:
        """The code of the definition `row` before its name as a whole word, empty when it does
        not hold it. A decorator above it can write the name too (`@routes.get("/x")` above
        `get`), also in its arguments (`@Build(with = User.Builder.class)` above `User`)."""
        code = "\n".join(self.code[int(row["start_line"]) - 1 : int(row["end_line"])])
        name = rf"(?<![\w$]){re.escape(row['name'])}(?![\w$])"
        depth = 0  # of the parentheses a decorator opened: its arguments can nest
        for m in re.finditer(rf"{_DECORATOR}|[()]|(?P<name>{name})", code):
            if depth or m["args"]:
                depth += m[0].endswith("(") - (m[0] == ")")
            elif m["name"]:
                return code[: m.start()]
        return ""


@dataclass(frozen=True, slots=True)
class SentTree:
    """A request's working tree: the files whose text answers, the paths it deletes, and why
    each other changed file is answered from the index."""

    head: str  # the label `overlay_head_sha` carries
    files: Mapping[str, SentFile]
    deleted: frozenset[str]
    unused: Mapping[str, str]
    moved: frozenset[str]  # the old paths of files whose new text is not here: their rows stay

    def replaces(self, path: str) -> bool:
        """Whether no index row of `path` describes the checkout."""
        return path in self.files or path in self.deleted

    def registrations(self) -> dict[str, tuple[Registration, ...]]:
        """What each path that `replaces` holds for registers now, but for a file of which
        that could not be read: its index rows stay."""
        stated = {p: f.registrations for p, f in self.files.items() if f.registrations is not None}
        return dict.fromkeys(self.deleted, ()) | stated

    def registrations_unread(self) -> list[str]:
        """The sent files whose registrations could not be read, which an answer that
        lists registrations notes: their index rows describe the indexed text."""
        return [p for p, f in self.files.items() if f.registrations is None]

    def compared(self, path: str) -> bool:
        """Whether an answer about `path` says what the edits did to it: not when they changed
        it and the index still answers for it."""
        return path not in self.unused and path not in self.moved

    def symbols(self) -> list[Any]:
        """What the sent files define."""
        return [s for f in self.files.values() for s in f.symbols]

    def named(self, name: str) -> list[dict[str, Any]]:
        """The rows of the definitions `name` names in the sent text (`po.symbols_named`)."""
        return [self.files[s.path].row(s) for s in po.symbols_named(self.symbols(), name)]

    def holding(self, literal: str, dirs: Sequence[str]) -> list[str]:
        """The sent files under `dirs` with a line that holds `literal`."""
        under = tuple(f"{d}/" for d in dirs)
        return [
            p
            for p, f in self.files.items()
            if p.startswith(under) and any(literal in text for text in f.lines)
        ]

    def disclosure(self, changes: Sequence[OverlayChange], *, known: bool) -> dict[str, Any]:
        """The answer's overlay fields; `known` says that `changes` come from a comparison
        with the index."""
        compared = known and bool(self.files or self.deleted)
        return {
            "overlay": True,
            "overlay_head_sha": self.head,
            **po.working_disclosure(self.unused, changes, known=compared),
        }


async def sent_tree(org: str, ns: str) -> SentTree | None:
    """The working tree this request sent, for a read of `ns`; None when it sent none. A tree
    of another repository is refused (`po.working_image`). Its files are parsed within
    `WORKING_PARSE_WINDOW_S`; a file of a language the index reads no symbols of, over the
    size cap, or whose parse failed or did not end, is `unused`."""
    from server.code.app.index.ingest_parse import fast_tier_langs
    from server.code.domain.index.repos import repo_for_namespace

    img = po.working_image(org, ns)
    if img is None:
        return None
    cfg = repo_for_namespace(org, ns)
    prefixes = tuple(cfg.path_prefixes) if cfg else ()
    hunks = po.new_side_hunks(img.diff)
    unsent = [p for p in hunks if p not in img.files]
    unused = dict.fromkeys(po.parsable_paths(unsent, prefixes, hunks), po.NOT_PARSED)
    removed = po.indexed_deletions(
        img.deleted_paths(), hunks.keys() | img.files.keys(), unused, prefixes
    )
    files: dict[str, SentFile] = {}
    kept: list[bool] = []
    end = time.monotonic() + po.WORKING_PARSE_WINDOW_S
    langs = fast_tier_langs()
    for path, text in img.files.items():
        source = await po.capped_read(img.read, path, unused)
        if source is None:
            continue
        parsed = await po.parse_symbols(org, ns, path, source, end, end)
        kept.append(parsed is not None and parsed.kept)
        if parsed is None:
            unused[path] = po.BUSY
        elif parsed.degraded:
            unused[path] = po.NOT_PARSED
        elif parsed.lang not in langs:
            unused[path] = po.LANGUAGE
        else:
            cells = notebook_source(source) if is_notebook_path(path) else None
            shown = cells.decode("utf-8", "replace") if cells else text
            lines, code = (tuple(t.split("\n")) for t in (shown, parsed.code or shown))
            files[path] = SentFile(
                path, parsed.lang, lines, code, parsed.symbols, parsed.registrations
            )
    outcome = "partial" if unused else "hit" if kept and all(kept) else "built"
    record_code_overlay(kind="working", outcome=outcome)
    moved = frozenset(p for p, new in removed.items() if po.keeps_rows(p, new, unused))
    return SentTree(img.head(), files, frozenset(removed) - moved, unused, moved)
