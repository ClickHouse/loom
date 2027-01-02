"""A stand-in for the listings the evidence pack's access sections read: each op's answer
to the caller by org and namespace (None for a read of the org), page by page, the
namespaces in scope, the namespaces whose gate refuses the caller, the bot registry and
each person's last activity, patched over `compliance_sections` so its readers run as they
do in a request."""

from __future__ import annotations

import io
import zipfile
from collections.abc import Mapping
from datetime import datetime
from typing import Any

import pytest

from server.insights.app import compliance_sections as sections
from tests.unit._evidence_pack import SINCE, UNTIL, pack_bytes, plan_of

ACCESS = ("grants", "bots", "credentials", "governance", "residency")
# Each listing's answer with no row, and its `next_cursor` after the last page.
EMPTY: Mapping[str, dict[str, Any]] = {
    "admin.users": {"users": [], "total": 0, "next_cursor": None},
    "grants.list": {"rows": [], "next_cursor": None},
    "delegation.list": {"delegations": [], "next_cursor": ""},
    "credentials.list": {"credentials": [], "next_cursor": None},
    "knowledge.source.list": {"sources": []},
    "live.source.list": {"sources": []},
    "knowledge.legal_hold.list": {"holds": [], "next_cursor": None},
    "tracker.source.list": {"sources": []},
}
Key = tuple[str, str, str | None]


class World:
    def __init__(self) -> None:
        self.pages: dict[Key, list[dict[str, Any]]] = {}
        self.namespaces: dict[str, list[str]] = {}
        self.refused: set[tuple[str, str | None]] = set()
        self.registry: list[dict[str, Any]] = []
        self.bots: dict[str, dict[str, Any]] = {}  # each bot as the listing answers it
        # The caller and the `platform` view of each registry read.
        self.bot_reads: list[tuple[Any, bool]] = []
        self.active: dict[tuple[str, str], datetime] = {}  # (org, subject): last activity
        self.calls: list[tuple[str, str, str | None, dict[str, Any]]] = []
        self.activity_reads: list[str] = []  # the org of each activity read
        self.activity_withheld = False  # the activity read answers None, as when unjudged

    def serve(self, op: str, org: str, namespace: str | None, *pages: dict[str, Any]) -> None:
        """`op`'s answer pages on (org, namespace), each over its empty answer; the pages
        are chained by `next_cursor`."""
        self.pages[(op, org, namespace)] = [{**EMPTY[op], **p} for p in pages]

    async def answer(
        self, name: str, org: str, namespace: str | None, **args: Any
    ) -> dict[str, Any] | None:
        self.calls.append((name, org, namespace, args))
        if (org, namespace) in self.refused:
            return None
        pages = self.pages.get((name, org, namespace)) or [dict(EMPTY[name])]
        at = int(args.get("cursor") or 0)
        page = dict(pages[at])
        if "next_cursor" in page:
            page["next_cursor"] = str(at + 1) if at + 1 < len(pages) else EMPTY[name]["next_cursor"]
        return page

    def install(self, monkeypatch: pytest.MonkeyPatch) -> World:
        async def in_scope(org: str) -> list[str]:
            return sorted(self.namespaces.get(org, []))

        async def listed() -> list[dict[str, Any]]:
            return list(self.registry)

        async def registry_bots(
            info: Any, rows: list[dict[str, Any]], *, platform: bool
        ) -> list[dict[str, Any]]:
            self.bot_reads.append((info, platform))
            return [self.bots[r["name"]] for r in rows]

        async def last_active_by_subject(org: str) -> dict[str, datetime] | None:
            self.activity_reads.append(org)
            if self.activity_withheld:
                return None
            return {s: at for (o, s), at in self.active.items() if o == org}

        monkeypatch.setattr(sections, "answer", self.answer)
        monkeypatch.setattr(sections, "in_scope", in_scope)
        monkeypatch.setattr(sections.machines, "listed", listed)
        monkeypatch.setattr(sections.account_admin, "registry_bots", registry_bots)
        monkeypatch.setattr(sections.admin_users, "last_active_by_subject", last_active_by_subject)
        return self


async def section_pages(section: str, org: str = "acme") -> list[list[dict[str, Any]]]:
    """Every page the section's reader yields for `org` over the test window."""
    window = sections.Window(SINCE, UNTIL)
    return [page async for page in sections.READERS[section].pages(org, window)]


async def pack_files(org: str = "acme", sections_: tuple[str, ...] = ACCESS) -> dict[str, bytes]:
    """A pack of `sections_` as its readers read them for `org`, by file name; the test
    installs a fake audit key and captures the route's writes first."""
    pages = {s: await section_pages(s, org) for s in sections_}
    data = await pack_bytes(plan_of(list(sections_), org=org), pages)
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        return {name: z.read(name) for name in z.namelist()}
