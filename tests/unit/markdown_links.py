"""Links and heading anchors of a Markdown page, as GitHub and the docs site render them."""

from __future__ import annotations

import html
import re
from pathlib import Path

LINK = re.compile(r"(?<!!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~).*?^\1", re.MULTILINE | re.DOTALL)
HEADING = re.compile(r"^#{1,6}\s+(.*?)\s*#*\s*$", re.MULTILINE)


def slug(heading: str) -> str:
    text = re.sub(r"<[^>]+>", "", heading).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    out = set()
    for h in HEADING.findall(FENCE.sub("", path.read_text())):
        base = slug(h)
        n = seen.get(base, 0)
        seen[base] = n + 1
        out.add(base if n == 0 else f"{base}-{n}")
    return out


def links(path: Path) -> list[str]:
    return LINK.findall(FENCE.sub("", path.read_text()))


def rendered(heading: str) -> str:
    """A heading's text as the docs site renders it: code spans verbatim, a link by its
    label, an autolink by its URL, no emphasis markers, inline HTML or entities, and an
    escaped character as itself."""
    out = []
    for part in re.split(r"(`[^`]*`)", heading):
        if len(part) > 1 and part[0] == part[-1] == "`":
            out.append(part[1:-1])
            continue
        part = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", part)
        part = re.sub(r"<((?:https?|mailto):[^\s>]*)>", r"\1", part)
        part = re.sub(r"(?<!\\)<[^>]+>", "", part)
        part = re.sub(r"\*\*(.+?)\*\*|\*(.+?)\*", lambda m: m[1] or m[2], part)
        part = re.sub(r"(?<!\w)__?(?=\S)(.+?)(?<=\S)__?(?!\w)", r"\1", part)
        part = re.sub(r"\\([!-/:-@\[-`{-~])", r"\1", part)
        out.append(html.unescape(part))
    return "".join(out).strip()


def site_ids(headings: list[tuple[int, str]]) -> list[str | None]:
    """The ids the docs site gives a page's headings, each given in page order as its level
    and Markdown text. The page title, a first level-one heading, gets none: the Blume codemod
    lifts a page's leading H1 into its frontmatter. The page's
    first run of numbered level-two headings are steps, each id'd from its Markdown
    (`procedureHeadingId` in docs/scripts/prepare-content.mjs). Any other heading gets
    github-slugger's id of its rendered text, a repeat numbered."""
    ids: list[str | None] = []
    seen: dict[str, int] = {}
    steps = "before"
    for i, (level, text) in enumerate(headings):
        if i == 0 and level == 1:
            ids.append(None)
            continue
        step = re.fullmatch(r"(\d+)\. (.+)", text) if level == 2 else None
        if level == 2:
            if steps == "before" and step:
                steps = "in"
            elif steps == "in" and not step:
                steps = "after"
        if step and steps == "in":
            words = re.sub(r"[^\w\s-]|_", "", f"{step[1]}-{step[2]}".lower()).strip()
            ids.append(re.sub(r"\s+", "-", words))
            continue
        base = site = re.sub(r"[^\w\- ]", "", rendered(text).lower()).replace(" ", "-")
        while site in seen:
            seen[base] += 1
            site = f"{base}-{seen[base]}"
        seen[site] = 0
        ids.append(site)
    return ids
