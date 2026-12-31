"""help.search and help.get: the docs this build ships (`server.core.paths.DOCS_DIR`),
indexed once per process.

The index is built by the first call that needs it (a search, or the assistant's check
of the op and setting names an answer writes), in a worker thread so the event loop
never waits on it, and kept for the life of the process: the docs are part of the build.
A read without the index splits its one page and builds nothing. A page that cannot be
read is left out; a build with no docs at all answers `available: false`."""

from __future__ import annotations

import asyncio
import functools
import logging
import threading
from pathlib import Path

from server.core.paths import DOCS_DIR
from server.help.api.models import (
    HelpGetInput,
    HelpGetOutput,
    HelpHit,
    HelpOutlineEntry,
    HelpSearchInput,
    HelpSearchOutput,
)
from server.help.domain import index as docs_index

log = logging.getLogger(__name__)

# Contributor pages and the site's build and dependency trees aren't shipped documentation.
_SKIPPED_DIRS = {"development", "dist", "node_modules"}
# The most text one help.get returns; a longer section or page is cut and marked truncated.
MAX_TEXT_CHARS = 16_000  # not a setting: bounds one tool result an agent reads

_built: docs_index.Index | None = None
_tried = False
_build_lock = threading.Lock()
# The pages this build ships, by path: walked once, since they change only with the build.
# It takes no lock: two first reads at once walk the same files to the same answer.
_files: dict[str, Path] | None = None
_NO_DOCS = "no documentation at %s: help answers unavailable"


def page_files(root: Path) -> dict[str, Path]:
    """The file of every indexed page under `root`, by the page's path, in path order."""
    out: dict[str, Path] = {}
    if not root.is_dir():
        return out
    for parent, dirs, files in root.walk():
        dirs[:] = [name for name in dirs if not name.startswith(".") and name not in _SKIPPED_DIRS]
        for name in files:
            if name.endswith(".md"):
                file = parent / name
                out[file.relative_to(root).as_posix()] = file
    return dict(sorted(out.items()))


def _text(path: str, file: Path) -> str | None:
    """A page's text, or None, with a warning, when it cannot be read."""
    try:
        return file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as e:
        log.warning("help leaves out %s, which cannot be read: %s", path, e)
        return None


def pages(root: Path) -> list[tuple[str, str]]:
    """Every indexed `(path, text)` page under `root`, in path order; a page that cannot
    be read is left out, with a warning."""
    read = ((path, _text(path, file)) for path, file in page_files(root).items())
    return [(path, text) for path, text in read if text is not None]


def _build() -> docs_index.Index | None:
    """Read and index the docs once: the result, none included, is kept for the process,
    since the docs change only with the build."""
    global _built, _tried
    with _build_lock:
        if not _tried:
            try:
                found = pages(DOCS_DIR)
                _built = docs_index.build(found) if found else None
                if not found:
                    log.warning(_NO_DOCS, DOCS_DIR)
                # A read comes from the index from here on: the pages kept for the
                # reads before it are held twice otherwise.
                _split_shipped.cache_clear()
            except Exception as e:  # noqa: BLE001 — a docs fault answers unavailable, never a 500
                log.warning("indexing the documentation failed, help answers unavailable: %s", e)
            finally:
                # Set only once the build has ended: a call that comes in meanwhile waits
                # on the lock in its own thread instead of reading no index.
                _tried = True
        return _built


async def index() -> docs_index.Index | None:
    """This process's index, built on the first call; None when no docs can be read."""
    return _built if _tried else await asyncio.to_thread(_build)


def _read_page(path: str) -> list[docs_index.Section] | None:
    """One page's sections, split from its file alone: an empty list for a page this
    build does not ship, cannot read or cannot split, None when it ships no docs."""
    global _files
    if _files is None:
        _files = page_files(DOCS_DIR)
        if not _files:
            log.warning(_NO_DOCS, DOCS_DIR)
    if not _files:
        return None
    file = _files.get(path)
    return _split_shipped(path, file) if file is not None else []


# The last pages read without the index: the reads of one `--help` name one page.
@functools.lru_cache(maxsize=8)
def _split_shipped(path: str, file: Path) -> list[docs_index.Section]:
    """The sections of the shipped page at `path`, read from `file`, kept: an empty
    list, with a warning, for a page that cannot be read or split."""
    text = _text(path, file)
    if text is None:
        return []
    try:
        return docs_index.split_page(path, text)
    except Exception as e:  # noqa: BLE001 — a docs fault answers not found, never a 500
        log.warning("help cannot split %s: %s", path, e)
        return []


async def page_sections(path: str) -> list[docs_index.Section] | None:
    """A page's sections, or None when this build has no docs to read. They come from
    the index once it is built. Without one the page is read and split alone, in a
    worker thread, so a read never waits for every page to be indexed and answers the
    same whether or not a build was tried."""
    if _built is not None:
        return docs_index.page_sections(_built, path)
    return await asyncio.to_thread(_read_page, path)


def reset() -> None:
    """Forget the index and the pages, so the next call reads the docs again (tests)."""
    global _built, _tried, _files
    with _build_lock:
        _built, _tried = None, False
    _files = None
    _split_shipped.cache_clear()


async def handle_help_search(inp: HelpSearchInput) -> HelpSearchOutput:
    ix = await index()
    if ix is None:
        return HelpSearchOutput(available=False, hits=[])
    hits = docs_index.search(ix, inp.query, inp.limit)
    return HelpSearchOutput(
        available=True,
        hits=[
            HelpHit(
                path=h.section.path,
                title=h.section.title,
                section=h.section.section,
                anchor=h.section.anchor,
                audience=h.section.audience,
                snippet=h.snippet,
                score=h.score,
            )
            for h in hits
        ],
    )


async def handle_help_get(inp: HelpGetInput) -> HelpGetOutput:
    path = inp.path.strip().removeprefix("docs/")
    sections = await page_sections(path)
    if sections is None:
        return HelpGetOutput(available=False, found=False, path=path)
    breadcrumb = docs_index.section_path(inp.section)
    anchor = inp.anchor.strip()
    section = docs_index.section_text(sections, breadcrumb, anchor)
    if section is None:
        return HelpGetOutput(available=True, found=False, path=path)
    text = section.text[inp.offset :]
    truncated = len(text) > MAX_TEXT_CHARS
    rest = inp.offset + MAX_TEXT_CHARS if truncated else 0
    # The outline is for finding another section: a page read, or one cut short.
    outline = not (breadcrumb or anchor) or truncated
    return HelpGetOutput(
        available=True,
        found=True,
        path=path,
        title=section.title,
        section=section.section,
        anchor=section.anchor,
        audience=section.audience,
        text=text[:MAX_TEXT_CHARS],
        truncated=truncated,
        next_offset=rest,
        sections=[
            HelpOutlineEntry(section=s.section, anchor=s.anchor, heading=s.heading)
            for s in sections
        ]
        if outline
        else [],
    )
