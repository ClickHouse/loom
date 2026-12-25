"""`loom erasure export` and `loom erasure speaker export`: what Loom holds for a user id or
namespaces, or what a saved preview found of one person, as one JSON file.

  loom erasure export --user-id u-42 --out u-42.json
  loom erasure export --namespace team-x --namespace team-y --out teams.json
  loom erasure speaker export --preview-file ana.json --out ana-export.json

Both call erasure.export and follow each section's next page to its last, writing every
page to FILE.partial as it arrives: one JSON object holding the first page's fields, each
section's rows in one array, and `counts`, the rows written per section. FILE takes the
name once the last page is written, readable by you only, never replacing a file made
there meanwhile. A refused or expired page, a page answered by a server that does not
page the export, or an interrupt deletes FILE.partial and exits 1 naming the page, so no
FILE is ever incomplete. Exit 0 once every page is written, 1 when the server refuses or
does not answer, 2 on a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import errno
import json
import os
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import IO, TYPE_CHECKING, Any, Final

from loom import cli_output
from loom.cli_curator import _line, _session_options
from loom.cli_docs import _escaped
from loom.errors import LoomError, NotAppliedError

if TYPE_CHECKING:
    from loom.erasure import ExportPages

SECTION_LIMIT: Final = 10_000
# Said when a later page outlived its continuation: the partial file was deleted.
EXPIRED: Final = (
    "This export's pages expired before it finished, so the file was incomplete and has "
    "been discarded."
)
_EXPORT_HELP: Final = (
    "Write what Loom holds for a user id or namespaces (erasure.export) into one JSON file, "
    "every page of every section: memory, knowledge, conversations and their threads, the "
    "request ledger, the audit log and the read receipts you may see. A user id needs an "
    "org admin, a namespace its admin, several namespaces an org admin. Exit 0 once every "
    "page is written; 1 when the server refuses or does not answer; 2 on a usage error."
)
_SPEAKER_HELP: Final = (
    "Write what a saved preview found of one person (erasure.export) into one JSON file: "
    "each listed document with only the person's passages, the derived rows and decisions "
    "that quote them, the rows you added, the read receipts naming them and, for an org "
    "admin, a Loom user's own rows. Needs admin on the preview's namespaces. Exit 0 once "
    "every page is written; 1 when the server refuses or does not answer; 2 on a usage error."
)


def _common_options(p: argparse.ArgumentParser) -> None:
    p.add_argument(
        "--out", metavar="FILE", required=True, help="a new file to write, readable by you only"
    )
    p.add_argument(
        "--section-limit",
        type=int,
        default=SECTION_LIMIT,
        help=f"rows a section on one page, 1 to 100000 (default {SECTION_LIMIT})",
    )
    p.add_argument("--json", action="store_true", help="print {path, bytes, sections} as JSON")
    _session_options(p)


def add_export_parser(cmds: Any, scope_options: Any) -> None:
    export = cmds.add_parser(
        "export",
        help="what Loom holds for a user id or namespaces, as one JSON file",
        description=_EXPORT_HELP,
    )
    scope_options(export)
    _common_options(export)


def add_speaker_export_parser(speaker_cmds: Any) -> None:
    export = speaker_cmds.add_parser(
        "export",
        help="what a saved preview found of the person, as one JSON file",
        description=_SPEAKER_HELP,
    )
    export.add_argument("--preview-file", metavar="FILE", required=True, help="a file --save wrote")
    export.add_argument("--requester", help="who asked for it (default: the signed-in subject)")
    _common_options(export)


# ============================================================
# The file
# ============================================================


@dataclass
class _Walk:
    """How far a walk got: the pages read, and the section of the page in flight."""

    pages: int = 0
    section: str = ""
    rows: dict[str, int] = field(default_factory=dict)

    def at(self) -> str:
        where = f"page {self.pages + 1}"
        return f"{where} ({self.section.replace('_', ' ')})" if self.section else where


def _sections(answer: Mapping[str, Any]) -> list[str]:
    """The sections an answer holds, in its order: each field that carries rows."""
    return [
        k for k, v in answer.items() if isinstance(v, Mapping) and isinstance(v.get("rows"), list)
    ]


def _write_rows(f: IO[str], rows: list[Any], n: int) -> int:
    """Write `rows` into a section's array that holds `n` rows; the count it then holds."""
    for row in rows:
        f.write(("," if n else "") + json.dumps(row, default=str))
        n += 1
    return n


async def write_pages(
    pages: ExportPages, first: Mapping[str, Any], f: IO[str], walk: _Walk
) -> None:
    """Write the export the answer `first` opens into `f`: the first page's fields, then
    each section's rows, its later pages read from `pages` as they are written (one page
    held at a time), then the rows written per section as `counts`."""
    sections = _sections(first)
    head = {k: v for k, v in first.items() if k not in sections and k != "counts"}
    f.write("{" + json.dumps(head, default=str)[1:-1])
    sep = "," if head else ""
    for name in sections:
        f.write(f"{sep}{json.dumps(name)}:[")
        sep = ","
        n = _write_rows(f, first[name]["rows"], 0)
        walk.section = name
        async for page in pages.section(name):
            walk.pages += 1
            n = _write_rows(f, (page.get(name) or {}).get("rows") or [], n)
        f.write("]")
        walk.rows[name] = n
    f.write(f'{sep}"counts":{json.dumps(walk.rows)}}}')


def _open_new(path: str) -> IO[str]:
    """A new file only its owner can read: an existing file or a link at `path` is
    refused, never followed or overwritten."""
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    return os.fdopen(os.open(path, flags, 0o600), "w", encoding="utf-8")


def _publish(partial: str, out: str) -> None:
    """Name the finished `partial` file `out`, never replacing a file made at `out` while
    the pages were read: a hard link, or on a file system that makes none, a rename after
    a last look. `partial` is gone either way; a taken `out` raises FileExistsError
    naming it."""
    try:
        os.link(partial, out)
    except OSError as e:
        if isinstance(e, FileExistsError) or os.path.lexists(out):
            os.remove(partial)
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), out) from None
        os.rename(partial, out)
    else:
        os.remove(partial)


async def _export(
    args: argparse.Namespace, base_url: str | None, body: dict[str, Any], walk: _Walk
) -> None:
    """Write every page of the export `body` asks for into `<out>.partial` and give it the
    name `--out` once the last page is written; `walk` keeps how far it got."""
    from loom.cli_erasure_saga import _agent
    from loom.erasure import ErasureClient

    partial = args.out + ".partial"
    async with _agent(args, base_url) as agent:
        client = ErasureClient(agent)
        first = await client.export(section_limit=args.section_limit, **body)
        # Raises for a first page a server a release behind answered, before any file.
        pages = client.export_pages(first)
        walk.pages = 1
        with _open_new(partial) as f:
            try:
                await write_pages(pages, first, f, walk)
            except BaseException:
                f.close()
                os.remove(partial)
                raise
    _publish(partial, args.out)
    if not args.json:
        cli_output.print_notes(first)


def export_lines(path: str, walk: _Walk) -> list[str]:
    found = ", ".join(f"{k.replace('_', ' ')} {n:,}" for k, n in walk.rows.items())
    pages = f"{walk.pages:,} page{'' if walk.pages == 1 else 's'}"
    return [f"Exported to {_escaped(path)} in {pages}: {found}"]


def _usage(args: argparse.Namespace) -> str | None:
    if not 1 <= args.section_limit <= 100_000:
        return "--section-limit takes 1 to 100000"
    for path in (args.out, args.out + ".partial"):
        if os.path.lexists(path):
            return f"{_escaped(path)} exists: name a new file"
    return None


def _run(args: argparse.Namespace, base_url: str | None, body: dict[str, Any]) -> int:
    walk = _Walk()
    try:
        asyncio.run(_export(args, base_url, body, walk))
    except NotAppliedError as e:
        cli_output.report("erasure export", e, args)
        print(f"loom erasure: {walk.at()}: nothing was written", file=sys.stderr)
        return 1
    except LoomError as e:
        if e.detail.get("reason") == "page_expired":
            message = EXPIRED
        else:
            message = f"{e.code}: {_line(str(e.detail.get('message') or e))}; nothing was written"
        print(f"loom erasure: {walk.at()}: {message}", file=sys.stderr)
        return 1
    except FileExistsError as e:
        taken = _escaped(str(e.filename or args.out))
        print(f"loom erasure: {taken} exists: nothing was written", file=sys.stderr)
        return 1
    except OSError as e:
        print(f"loom erasure: {_line(e)}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(f"loom erasure: interrupted at {walk.at()}: nothing was written", file=sys.stderr)
        return 1
    if args.json:
        size = os.path.getsize(args.out)
        print(json.dumps({"path": args.out, "bytes": size, "sections": walk.rows}))
    else:
        print("\n".join(export_lines(args.out, walk)))
    return 0


def run_export(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure export`."""
    from loom.cli_erasure_saga import _refused, _requester, scope_of

    if refusal := _usage(args):
        print(f"loom erasure: {refusal}", file=sys.stderr)
        return 2
    scope_type, scope_value = scope_of(args)
    try:
        requester = _requester(args, base_url)
    except LoomError as e:
        return _refused(e)
    body = {"scope_type": scope_type, "scope_value": scope_value, "requester": requester}
    return _run(args, base_url, body)


def run_speaker_export(args: argparse.Namespace, base_url: str | None) -> int:
    """Run `loom erasure speaker export`: the request the saved preview builds, exported."""
    from loom.cli_erasure import _read_saved
    from loom.cli_erasure_saga import _refused, _requester
    from loom.erasure import speaker_request_from_preview

    if refusal := _usage(args):
        print(f"loom erasure: {refusal}", file=sys.stderr)
        return 2
    try:
        saved = _read_saved(args.preview_file)
        requester = _requester(args, base_url)
        request = speaker_request_from_preview(saved, requester=requester)
    except (OSError, ValueError) as e:
        print(f"loom erasure: {_line(e)}", file=sys.stderr)
        return 2
    except LoomError as e:
        return _refused(e)
    body = {k: request[k] for k in ("scope_type", "scope_value", "requester")}
    return _run(args, base_url, body)


__all__ = [
    "SECTION_LIMIT",
    "add_export_parser",
    "add_speaker_export_parser",
    "export_lines",
    "run_export",
    "run_speaker_export",
    "write_pages",
]
